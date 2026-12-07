# G4 车辆导航可视化

基于 Leaflet、Python 本地服务和 SQLite 路网的车辆导航可视化课程作业。前端负责地图交互、路线候选、交通事件、车辆动画和算法成果展示；后端负责路网吸附、路径搜索和多路径规划。

A4 负责：前端界面、地图可视化、路线摘要、车辆动画、分享导出和自测文档。

## 目录结构

```text
.
├─ .github/workflows/ci.yml     # 源码结构检查
├─ api/                         # 本地 HTTP 入口
│  ├─ server.py                 # 导航服务入口
│  └─ a3_server.py              # A3 性能服务入口
├─ data/                        # 小体积元数据；SQLite/CH 缓存不进 Git
│  ├─ metadata.json
│  ├─ merge9/                   # 数据验收与来源清单
│  ├─ server/                   # 运行时数据库目录（空占位）
│  └─ ch-cache/                 # CH 缓存目录（空占位）
├─ docs/                        # A4 文档、接口协议、数据说明
├─ src/path_planning/           # 路网服务、多路径、交通、A3 适配
├─ tests/                       # 结构/导入烟雾测试
├─ tools/                       # 数据处理、CH 回放、打包脚本
├─ web/                         # 前端页面、Leaflet、API 客户端
│  ├─ index.html
│  ├─ app.js
│  ├─ styles.css
│  ├─ assets/leaflet/
│  └─ mock/
├─ workspaces/                  # A2/A3 工作区说明（大文件不进 Git）
├─ CHANGELOG.md
├─ LICENSE
├─ pyproject.toml
├─ requirements.txt
└─ start-server.bat
```

## 运行源码

### 1. 准备 Python

- Python 3.10+
- 安装依赖：

```bat
python -m pip install -r requirements.txt
```

`pyproject.toml` 声明了 `numpy`；A2/A3 运行还需要对应的算法运行时。

### 2. 准备路网数据

仓库不提交大文件，因为广东 SQLite 约 1.86 GiB、CH 缓存约 85 MiB、桌面包约 1 GiB，超过 GitHub 单文件 100 MiB 限制。

两种方式：

1. **使用完整桌面包**：从 GitHub Releases 下载 `G4VehicleNavigation-desktop-v3.1.4-full.zip`，解压后双击 `Start-G4.bat`（推荐验收/答辩）。
2. **源码开发**：把 `data` 目录放到仓库根目录，结构为：

```text
data/
├─ server/
│  ├─ guangdong-roads.sqlite
│  ├─ shenzhen-roads.sqlite
│  └─ nanshan-roads.sqlite
├─ ch-cache/
│  └─ g4-guangdong-ch-*.cache
└─ ch-events-guangdong.json
```

也可以设置：

```bat
set G4_DATA_ROOT=D:\G4\data
```

### 3. 启动

```bat
start-server.bat
```

或：

```bat
python api\server.py
```

浏览器打开 `http://127.0.0.1:5173/`。

`api/server.py` 会把仓库根目录加入 `sys.path`，从 `src.path_planning.navigation_server` 启动服务，静态页面从 `web/` 读取。

### 4. 桌面包

完整包包含：

- 最终 Web UI
- merge9 三套路网
- CH 缓存
- Python / pywebview 运行时
- A2/A3 运行时
- `docs/A4_*.docx`

入口：`Start-G4.bat` 或 `G4VehicleNavigation.exe`。

## 主要接口

| 接口 | 用途 |
|---|---|
| `POST /api/route` | 单路线（Dijkstra/A*/双向 A*/CH） |
| `POST /api/v1/routes/multi` | 多路径、偏好、交通、能耗 |
| `POST /api/v1/routes/reroute` | 拥堵/封路/偏航/低电量/手动重规划 |
| `GET /api/v1/traffic/scenario` | 交通拥堵图层 |
| `POST /api/external-routes` | OSRM / Valhalla 外部路线 |
| `GET /api/health` | 服务和数据集状态 |
| `POST /api/startup/retry` | 启动重试 |
| `GET /api/ch/events` | CH 预处理回放 |

## 文档

- [A4 可视化实现说明](docs/A4_可视化实现说明.md)
- [A4 用户手册](docs/A4_用户手册.md)
- [A4 系统设计文档](docs/A4_系统设计文档.md)
- [A4 自测与修复记录](docs/A4_自测与修复记录.md)
- [数据说明](data/server/README.md)
- [接口契约](docs/前端接口总契约.md)

Word 版在 `docs/A4_*.docx`，并已打包进完整桌面包。

## 上传到 GitHub

本目录是**上传准备版**，已执行 `git init -b main` 并完成首个本地 commit；当前工作工程没有被移动。

1. 在 GitHub 网页新建仓库（不要勾选自动生成 README/.gitignore）；
2. 在本目录执行：

```bat
cd G4-navigation-github
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

如果使用 SSH：

```bat
git remote add origin git@github.com:<你的用户名>/<仓库名>.git
```

3. 如果远程仓库已经有 README 等初始提交：

```bat
git pull --rebase origin main
git push -u origin main
```

### 认证说明

GitHub 不再接受账号密码作为 HTTPS 密码。二选一：

- 使用 GitHub Desktop 登录后 push；
- 使用 Personal Access Token（PAT，至少 `repo` 或 Contents 写权限）作为密码；
- 使用 SSH key。

### 注意

- 不要提交 `data/server/*.sqlite`、`data/ch-cache/*.cache`、`desktop-release/`、`releases/`、`a2-runtime/`、`a3-runtime/`；
- `.gitignore` 已排除这些路径；
- 大文件放到 GitHub Releases，不要强行 `git add -f`；
- 上传后到 Actions 页面确认 `CI` 绿色。

## 已知限制

- 仓库只含源码和小体积元数据；不配置数据时无法直接规划。
- A2 原生数据集/结果表依赖 A2 runtime 缓存；缺失时页面回退显示。
- 自定义交通事件暂不持久化；地图覆盖只对当前路线边有几何。
- 完整功能以 v3.1.4 桌面包为准。

## License

MIT，见 `LICENSE`。
