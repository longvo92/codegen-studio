"""Portable, versioned application settings. Importing this module needs no Qt or YAML."""

import os
import re
import sys
from copy import deepcopy
from pathlib import Path

from . import consistency, theme, userrules
from .fileio import write_text_atomic

SCHEMA_VERSION = 2


def defaults():
    return {
        'schema_version': SCHEMA_VERSION,
        'appearance': {'language': 'en', 'theme': theme.LIGHT},
        'display': {'comment': True, 'unimportant': True, 'hide_identical': False,
                    'muted_rules': []},
        'compare': {'exclude': [], 'arxml_only': False,
                    'file_formats': [], 'check_consistency': False},
        'code_check': {'exclude': [], 'ignore_regex': '',
                       'policy': consistency.load_checker_config(None)},
        'report': {'theme': theme.DARK, 'enabled': True, 'max_diff_lines': 0},
        # ARXML repair inputs: where the generated ARXML is (empty: searched
        # around CURRENT) and an optional AUTOSAR XSD for the write
        'repair': {'codegen_root': '', 'xsd': ''},
    }


def settings_path():
    if sys.platform == 'win32':
        base = Path(os.environ.get('APPDATA') or Path.home() / 'AppData' / 'Roaming')
        return base / 'CodeGenStudio' / 'settings.yaml'
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support' / 'CodeGenStudio' / 'settings.yaml'
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'codegen-studio' / 'settings.yaml'


# Settings that existed in an earlier release and were removed on purpose
# (the variable-rename quick check, exit-zero mode). A schema 1 file that still
# carries one loads silently and the key is dropped, so the next save no longer
# writes it; any OTHER unknown key (and any retired key in a schema 2 file) is
# still an error, so a typo never passes silently.
_RETIRED_KEYS = frozenset({
    ('compare', 'skip_var_renames'),
    ('compare', 'exit_zero'),
})


def _merge(base, supplied, location='config', retired=frozenset()):
    if not isinstance(supplied, dict):
        raise ValueError('{} must be an object'.format(location))
    for key, value in supplied.items():
        if key not in base:
            section = tuple(location.split('.')[1:]) + (key,)
            if section not in retired:
                raise ValueError('unknown setting: {}.{}'.format(location, key))
            continue
        if isinstance(base[key], dict):
            _merge(base[key], value, '{}.{}'.format(location, key), retired)
        else:
            base[key] = value


def _upgrade(supplied):
    """``(settings, retired keys)`` with a schema 1 file brought to schema 2:
    ``compare.custom_rules`` becomes ``compare.file_formats`` (consecutive rules
    with one extension set share a format) and the retired keys are tolerated.
    A schema 2 file is returned as it is; ``custom_rules`` there is an error."""
    # a file without a version is a schema 1 file: the defaults used to supply it
    if not isinstance(supplied, dict) or supplied.get('schema_version', 1) != 1:
        return supplied, frozenset()
    value = dict(supplied)
    value['schema_version'] = SCHEMA_VERSION
    compare = value.get('compare')
    if isinstance(compare, dict) and 'custom_rules' in compare:
        compare = dict(compare)
        legacy = compare.pop('custom_rules')
        if not isinstance(legacy, list):
            raise ValueError('compare.custom_rules must be a list')
        formats = userrules.from_legacy(legacy, strict=True)
        compare['file_formats'] = userrules.formats_as_items(formats)
        value['compare'] = compare
    return value, _RETIRED_KEYS


def validate(supplied):
    """Settings merged over the defaults, or ``ValueError``. A schema 1 file is
    upgraded (see :func:`_upgrade`); the result is always schema 2."""
    supplied, retired = _upgrade(supplied)
    config = defaults()
    _merge(config, supplied, retired=retired)
    if type(config['schema_version']) is not int or config['schema_version'] != SCHEMA_VERSION:
        raise ValueError('unsupported schema_version')
    if config['appearance']['language'] not in ('en', 'vi'):
        raise ValueError('appearance.language must be en or vi')
    for section in ('appearance', 'report'):
        if config[section]['theme'] not in theme.THEMES:
            raise ValueError('{}.theme is invalid'.format(section))
    for section, keys in (('display', ('comment', 'unimportant', 'hide_identical')),
                          ('compare', ('arxml_only', 'check_consistency')),
                          ('report', ('enabled',))):
        for key in keys:
            if type(config[section][key]) is not bool:
                raise ValueError('{}.{} must be boolean'.format(section, key))
    if type(config['report']['max_diff_lines']) is not int or config['report']['max_diff_lines'] < 0:
        raise ValueError('report.max_diff_lines must be a nonnegative integer')
    for section in ('compare', 'code_check'):
        value = config[section]['exclude']
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise ValueError('{}.exclude must be a list of nonempty strings'.format(section))
    if not isinstance(config['code_check']['ignore_regex'], str):
        raise ValueError('code_check.ignore_regex must be a string')
    for key in ('codegen_root', 'xsd'):
        if not isinstance(config['repair'][key], str):
            raise ValueError('repair.{} must be a string'.format(key))
    policy = config['code_check']['policy']
    consistency._validate_config(policy)
    consistency.validate_checker_regex(policy, config['code_check']['ignore_regex'])
    muted = config['display']['muted_rules']
    if not isinstance(muted, list) or not all(isinstance(v, str) and v for v in muted):
        raise ValueError('display.muted_rules must be a list of nonempty strings')
    config['compare']['file_formats'] = userrules.formats_as_items(
        userrules.validate_formats(config['compare']['file_formats']))
    return config


def _yaml():
    try:
        import yaml
    except ImportError as exc:
        raise ValueError('YAML config requires PyYAML; install codegen-compare-tool[config]') from exc
    return yaml


def parse_yaml(raw):
    yaml = _yaml()

    class UniqueLoader(yaml.SafeLoader):
        pass

    # YAML 1.1 treats policy severities `off`/`on` as booleans. The app schema
    # uses only true/false for flags; leave policy words as strings.
    UniqueLoader.yaml_implicit_resolvers = {
        key: [(tag, pattern) for tag, pattern in resolvers
              if tag != 'tag:yaml.org,2002:bool']
        for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()}
    boolean = re.compile(r'^(?:true|false)$', re.IGNORECASE)
    UniqueLoader.add_implicit_resolver('tag:yaml.org,2002:bool', boolean, 'tTfF')

    def mapping(loader, node):
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node)
            if not isinstance(key, str) or key in result:
                raise ValueError('duplicate or non-string YAML key: {}'.format(key))
            result[key] = loader.construct_object(value_node)
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    try:
        supplied = yaml.load(raw, Loader=UniqueLoader)
    except yaml.YAMLError as exc:
        raise ValueError('invalid YAML: {}'.format(exc)) from exc
    return supplied


def load(path):
    supplied = parse_yaml(Path(path).read_text(encoding='utf-8'))
    return validate(supplied)


def save(path, config):
    yaml = _yaml()
    value = validate(deepcopy(config))
    write_text_atomic(path, yaml.safe_dump(value, allow_unicode=True, sort_keys=False),
                      parents=True)


RECOVERY_REQUIRED = 'Import a valid config or restore defaults before saving.'


class SettingsStore:
    """The personal settings file and the settings in use.

    ``config`` is what the program runs with; a launch may override parts of
    it in memory (``--exclude``, ``--theme``...). ``recovering`` is set when
    the file could not be loaded: ``config`` holds defaults and the unreadable
    file is only replaced by an explicit ``save(..., recover=True)``. Qt-free,
    so the CLI and the viewer share it.
    """

    def __init__(self, path=None, *, recovering=False):
        self.path = settings_path() if path is None else Path(path)
        self.recovering = recovering
        if recovering or not self.path.exists():
            self.config = defaults()
        else:
            self.config = load(self.path)

    def _write(self, config, recover=False):
        if self.recovering and not recover:
            raise ValueError(RECOVERY_REQUIRED)
        save(self.path, config)
        self.recovering = False

    def save(self, config, *, recover=False):
        """Write ``config`` and make it the settings in use. A refused or
        failed write raises and leaves ``self.config`` as it was."""
        value = validate(deepcopy(config))
        self._write(value, recover)
        self.config = value

    def stored(self):
        """The settings as saved in the file (defaults when there is none or
        the store is recovering), without any launch override. Raises
        ``ValueError`` and the like when the file cannot be read."""
        if self.recovering or not self.path.exists():
            return defaults()
        return load(self.path)

    def save_section(self, section, values):
        """Persist ``values`` into one section of the file and nothing else.

        The file is read again first, so launch overrides held only in memory
        are never written back by a quick toggle. False when nothing could be
        written; the settings in use change only on success.
        """
        try:
            stored = load(self.path) if self.path.exists() else defaults()
            stored[section].update(values)
            self._write(stored)
        except (OSError, UnicodeError, ValueError):
            return False
        self.config[section].update(values)
        return True


def settings_layer(config):
    """The rule layer of the personal settings (``compare.file_formats``)."""
    return userrules.RuleLayer('settings', 'settings',
                               userrules.validate_formats(config['compare']['file_formats']))
