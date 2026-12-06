"""기존 Tk 실행기를 재사용하여 ORBIT만 별도 프로세스로 실행한다."""

import tkinter as tk
from pathlib import Path

from launcher_window import NexusLauncher


def main():
    """Nexus 런처와 독립된 ORBIT 창을 연다."""
    window = tk.Tk()
    NexusLauncher(window,name="ORBIT",entrypoint=Path(__file__).resolve().with_name("orbit_main.py"))
    window.mainloop()


if __name__=="__main__":
    main()
