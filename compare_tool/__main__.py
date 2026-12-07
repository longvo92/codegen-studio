import multiprocessing
import sys

from .main import main

multiprocessing.freeze_support()
sys.exit(main())
