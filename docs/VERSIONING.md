# 本地版本记录

Git 记录源码、依赖锁定、测试和工程文档。第一个提交记录初始化时的实况，此前过程可查验收报告和实施计划。真实导出、Markdown 档案、审核数据库和本机验收材料由对应资料目录及验证备份保存。

`p0-baseline` 指向 `428b693`。在独立工作区重跑了基线的 103 项测试，并核对运行环境的 26 个依赖版本与锁定文件一致。

查看提交、改动和基线：

```powershell
git status --short --branch
git log --oneline --decorate
git show --stat p0-baseline
```

后续改动按完成的功能提交，提交前查看 `git diff --cached --name-only` 与实际改动，并运行全量测试。正式回退已有的后续代码提交时用 `git revert <commit>` 保留反向提交。查看旧代码或做恢复演练时先开独立工作区。

```powershell
git worktree add --detach .local/verify-p0 p0-baseline
Push-Location .local/verify-p0
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
Pop-Location
```

运行旧代码时给启动器单独的 `--home` 和 `--port`。资料回退使用应用「设置」页的已验证备份，先恢复到独立目录并核验，再使用恢复后的目录。备份和 Git 提交共同保留代码与资料的对应状态。
