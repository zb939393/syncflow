# SyncFlow

原创文件同步工具：Python 标准库实现同步引擎，浏览器本地界面，支持本地目录、FTP、SFTP 互相同步。不依赖任何商业软件的代码、商标或授权机制。

## 功能

- **同步模式**：双向同步、单向同步（A→B / B→A），通过状态数据库区分「新增文件」和「对方删除」，避免误删
- **冲突处理**：较新优先 / 以 A 为准 / 以 B 为准 / 跳过并记录；可选内容哈希二次校验
- **删除策略**：同步删除 / 保留孤立文件 / 归档后删除；覆盖或删除前自动留版本
- **过滤规则**：包含与排除通配符、隐藏文件、大小上限、白名单模式
- **自动化**：按间隔 / 每天 / 每周定时同步，目录变化实时触发
- **实用工具**：干跑预览、运行日志、配置导入导出、命令行模式
- **远程直连**：本地 ↔ 本地、本地 ↔ FTP/SFTP、FTP ↔ SFTP，任意组合
- **安全归档**：把目录打包成单个自校验压缩包，逐文件哈希验证后才可用；恢复时先备份旧目录再原子切换，支持一键回滚

## 快速开始

1. 安装依赖（只用本地同步可跳过；SFTP 必需）：

   ```bash
   python -m pip install -r requirements.txt
   ```

2. 双击 `启动.bat`，或执行 `python main.py`，浏览器会打开 `http://127.0.0.1:8899/`。
3. 新建任务，填写两侧目录路径或远程 URL，选择同步模式后即可预览或同步。

### macOS / Linux

- 需要 **Python 3.10+**。macOS 自带 Python 通常版本偏低，建议从 [python.org](https://www.python.org/downloads/macos/) 安装新版。
- 安装依赖：`python3 -m pip install -r requirements.txt`
- 启动：终端执行 `./启动.command`（首次需先 `chmod +x 启动.command`），或直接 `python3 main.py`，然后浏览器打开 `http://127.0.0.1:8899/`。
- 核心同步、过滤、定时、实时、FTP/SFTP 直连在所有平台行为一致；`启动.bat` 是 Windows 专用脚本。
- Mac 上目录选择器从文件系统根目录 `/` 开始浏览，「打开目录」调用系统 `open` 命令。

命令行模式：

```bash
python main.py --list
python main.py --sync 任务名
python main.py --preview 任务名
python main.py --port 8899
```

## 远程目录

在目录输入框中直接填 URL，或点任务编辑弹窗里的「远程…」按钮生成：

```
ftp://user:password@host:21/path/to/dir
sftp://user:password@host:22/path/to/dir
sftp://user@host:22/path?key=C:/keys/id_rsa
```

SFTP 私钥支持 RSA / Ed25519 / ECDSA，私钥有口令时在密码框填写。端口可省略。

## 安全归档

适合整目录搬家、重要节点备份，或担心逐文件同步出现"同步到一半"的场景。在「安全归档」标签页里操作：

1. 填写**源目录**和**归档目录**（归档目录可以是 NAS 共享盘），点「开始打包」
2. 流程依次为：扫描 → 打包 → 一致性复查 → 试解压逐文件比对 → 带哈希校验地复制到归档目录
3. 任一步失败都不会产出可用的包；源目录全程只读
4. 需要恢复时填入压缩包路径和目标目录，点「校验并恢复」；现有目标会先改名为 `.bak-时间戳` 保留
5. 出问题就在历史记录里点「回滚」，把恢复前的目录换回来；被换出的内容也不会删除，保留为 `.failed-会话号`

包内自带 `.syncflow-manifest.json`（记录每个文件的 SHA-256、大小、时间、权限），因此单个 `.tar.gz` 文件自带校验依据，可独立校验。

注意：打包期间源目录应停止写入；工具会前后两次扫描并对哈希，发现变化直接失败，不会生成一个"看似成功"的包。

## 项目结构

| 路径 | 说明 |
| --- | --- |
| `main.py` | 入口：启动本地服务或执行 CLI 命令 |
| `syncflow/` | 引擎、数据模型、过滤、状态存储、调度、VFS、HTTP 服务 |
| `syncflow/fs.py` | 虚拟文件系统层：LocalFS / FTPFS / SFTPFS |
| `syncflow/archive.py` | 安全归档引擎：打包、一致性校验、试解压比对、恢复与回滚 |
| `web/` | 浏览器界面（原生 HTML/CSS/JS，无前端依赖） |
| `tests/` | 本地回归测试 + FTP/SFTP 真实协议集成测试 |
| `data/` | 运行时配置、状态、日志（不纳入版本控制） |
| `启动.bat` / `启动.command` | Windows / macOS·Linux 启动脚本 |

## 测试

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

当前 20 项测试全部通过，其中包含本机 FTP 服务和进程内 SFTP 服务的真实双向同步验证，以及安全归档的打包/校验/恢复/回滚/失败路径测试。

## 注意事项

- 远程账号密码以明文保存在 `data/config.json`，该目录已加入 `.gitignore`，请勿外传配置文件。
- FTP 部分服务端不支持设置时间戳，此时以内容大小 / 哈希作为变更判断依据。
- 远程 ↔ 远程同步经本机中转，不是服务器间直传。
- 更多细节见 [更新说明.md](更新说明.md)。
