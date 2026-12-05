"""``python -m mail_server``: run the command line entry point."""

import sys

from mail_server.main import main

if __name__ == "__main__":
    sys.exit(main())
