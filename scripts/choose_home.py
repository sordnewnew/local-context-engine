"""Select an app data directory (containing vault/data/backups), then launch."""
import subprocess
import sys
import tkinter as tk
from tkinter import filedialog
from pathlib import Path

base = Path(__file__).resolve().parents[1]
window = tk.Tk()
window.withdraw()
selected = filedialog.askdirectory(title='选择 My Context 数据目录（其中创建 vault、data、backups）')
window.destroy()
if selected:
    subprocess.run([sys.executable, '-m', 'app.cli', 'serve', '--home', selected], cwd=base, check=True)
