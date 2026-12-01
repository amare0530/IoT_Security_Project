"""python -m demo  ->  live demo in the browser (demo/web_server.py).

    python -m demo            browser view, press 下一步 for each step
    python -m demo --auto     browser view, plays the tour by itself
    python -m demo --check    self-test without any display
    python -m demo --tui      the same tour drawn inside the terminal
"""

import sys

argv = sys.argv[1:]
if "--tui" in argv or "--check" in argv:
    from demo.launcher import main

    raise SystemExit(main([arg for arg in argv if arg != "--tui"]))

from demo.web_server import main

raise SystemExit(main(argv))
