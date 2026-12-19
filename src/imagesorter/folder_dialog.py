"""Run Tk on a dedicated process main thread."""
import json
import subprocess
import sys
import threading
from pathlib import Path


class FolderDialog:
    def __init__(self):
        self.lock = threading.Lock()
        self.process = None
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            if self.process is not None:
                self.process.kill()
                self.process.wait()

    def pick_folder(self, title, initial):
        try:
            with self.lock:
                if self.closed:
                    return {"cancelled": True}
                self.process = subprocess.Popen(
                    [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), title, initial],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            with self.process as proc:
                try:
                    output, _ = proc.communicate(timeout=600)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    return {"unsupported": True, "error": "选择文件夹超时"}
                if proc.returncode == 0:
                    return json.loads(output)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            with self.lock:
                self.process = None
        return {"unsupported": True, "error": "无法打开系统文件夹窗口，请检查桌面和 tkinter"}


def show_dialog(title, initial):
    from tkinter import Tk, filedialog

    root = Tk()
    try:
        # Give Windows a mapped owner so the modal can receive focus and be
        # recovered from the taskbar. Keep the owner behind the dialog.
        if sys.platform == "win32":
            root.title(title)
            root.geometry(f"1x1+{root.winfo_screenwidth() // 2}+{root.winfo_screenheight() // 2}")
            root.attributes("-alpha", 0.01)
            root.update()
        else:
            root.withdraw()
        root.attributes("-topmost", True)
        root.lift()
        root.focus_force()
        path = filedialog.askdirectory(parent=root, title=title, initialdir=initial, mustexist=True)
        return {"path": str(Path(path).absolute())} if path else {"cancelled": True}
    finally:
        root.destroy()


if __name__ == "__main__":
    print(json.dumps(show_dialog(*sys.argv[1:])))
