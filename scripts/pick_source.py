"""User-initiated native picker. Runs in its own main thread on macOS/Windows."""
import json
import sys
import tkinter as tk
from tkinter import filedialog

window = tk.Tk()
window.withdraw()
window.attributes('-topmost', True)
if len(sys.argv) > 1 and sys.argv[1] == 'directory':
    result = filedialog.askdirectory(title='选择需要导入的本地文档目录', parent=window)
else:
    result = filedialog.askopenfilename(title='选择本地聊天导出或备忘录', parent=window,
        filetypes=[('支持的资料', '*.zip *.json *.jsonl *.html *.txt *.md *.docx'), ('所有文件', '*')])
window.destroy()
print(json.dumps({'path': result}, ensure_ascii=True))
