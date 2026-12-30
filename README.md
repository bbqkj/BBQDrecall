# BBQDrecall：本地以图搜图 / 以图搜视频的开源实现（后端 + 桌面客户端）

> 推荐标签：Python · PySide6 · FastAPI · Chinese-CLIP · 以图搜图 · 以图搜视频 · 向量检索 · 重复文件清理 · 本地媒体管理
>
> 一个**纯本地运行**的相似内容检索与资源整理套件：后端负责语义索引与检索，桌面客户端提供七大功能页，配套网页管理端。媒体文件与索引全部留在自己电脑上，不上传任何内容。

本项目由 **2 个子项目**组成，二者可配合使用，也可单独使用：

| 子项目 | 目录 | 技术栈 | 作用 |
|---|---|---|---|
| **sortFile 桌面客户端** | `client/` | PySide6 / Python 3.10+ | 七页图形界面：整理文件夹、相似资源比对、内容搜索、更新索引、监听重命名等 |
| **Drecall 检索后端** | `backend/` | FastAPI + Chinese-CLIP + SQLite | 语义编码、向量检索、文件夹投票聚合、网页管理端与 HTTP API |

> **配图说明**：除架构图外，本文所有界面图均为**真实运行截图**（真实索引规模、真实检索结果与真实缩略图色彩），并已对真实文件路径、文件名、目录名、磁盘容量、硬件型号与缩略图画面做**马赛克打码**，看不清具体是什么，不含可识别的个人信息。对应 PNG 原件在仓库 `docs/images/` 下，发布到 CSDN 时可直接上传该目录中的图片。

**七大功能页 + 后端网页管理端 · 一图看全**

![BBQDrecall 真实界面功能总览](docs/images/01-overview.png)

![BBQDrecall 双子项目架构](docs/images/02-architecture.png)

---

## 一、核心功能与图解

### 1.1 桌面客户端（client/ · sortFile）

深色主题桌面应用，左侧导航分为「整理与比对」「数据」两组，共 7 个功能页：

| 功能页 | 说明 |
|---|---|
| **整理文件夹** | 把文件夹内资源按相似度整理到父目录，或直接原地重命名排序；支持「赋值父名 / 相似排序 / 赋值时间」三种命名方式、一键逆序还原与整理历史快照 |
| **相似资源·文件夹** | 三种模式共用一页：`文件夹:全库`（找相似文件夹）、`文件夹:文件夹`（两夹定点比对）、`文件夹自查`（夹内两两比对），各模式选项独立缓存 |
| **相似资源·视频** | 拖入**一个视频**，用其全片抽帧向量查库，按文件聚合返回覆盖率与命中时间点，适合找同一素材的剪辑版/不同清晰度版本 |
| **相似资源·全库互查** | 跨文件夹高置信文件对按文件夹对投票聚合，客户端只做并查集聚束，剔除规则与投票均由后端计算 |
| **内容搜索** | 图片或中文描述检索，QListView 虚拟滚动卡片网格；类型/来源/排除/分数/关键词二次筛选只过滤本次结果，不重查库 |
| **更新索引** | 与网页版同口径的「建立索引」「全量重扫」两个整库按钮，展示索引概况 |
| **监听重命名** | 轮询目录本层，只认主干为 `download` 且修改时间稳定 1 秒的文件，用 UUID 改名防撞名 |

此外还有：自绘标题栏（置顶、收起/展开、背景透明度滑块、建立索引/清空回收站快捷动作）、磁盘空间面板、运行日志、**后端一键启动**（默认自动定位同仓库 `backend/run.bat`，可改）以及后端离线时的降级提示。

**① 整理文件夹：三种命名方式 / 磁盘空间 / 一键还原**

![整理文件夹](docs/images/03-client-folder.png)

**② 相似资源·文件夹：`文件夹:全库` / `文件夹:文件夹` / `文件夹自查` 三种模式**

![相似资源·文件夹](docs/images/04-client-folder-match.png)

**③ 相似资源·视频：单视频查库，按文件聚合显示覆盖率、时长与分数**

![相似资源·视频](docs/images/05-client-video-match.png)

**④ 相似资源·全库互查：投票聚合、置信分档与聚束结果**

![相似资源·全库互查](docs/images/06-client-dupes.png)

**⑤ 内容搜索：以图 / 中文描述搜图，卡片网格与二次筛选**

![内容搜索](docs/images/07-client-search.png)

**⑥ 更新索引：建立索引 / 全量重扫与分阶段进度**

![更新索引](docs/images/08-client-index.png)

**⑦ 监听重命名：download 文件自动改名与记录**

![监听重命名](docs/images/09-client-watch.png)

### 1.2 检索后端（backend/ · Drecall）

- **多目录语料索引**：`config.yaml` 配置任意来源目录；「建立索引」按目录 mtime 缓存做增量扫描，中断后从 `pending` 续跑；「全量重扫」逐文件真比对，可发现原地改写。
- **以图搜图 / 文字搜图**：Chinese-CLIP ViT-B/16 编码，帧级候选 → 按文件聚合去重，支持集合、来源、排除集与阈值过滤。
- **视频多帧检索**：均匀采样 + pHash 去重；`POST /api/file_match` 一次 `search_many` 扫全库，按文件聚合返回覆盖率与封面帧。
- **文件夹相似排序与同源发现**：`folder_order` 贪心最近邻串联；`folder_match` 多处相似；`folder_match_more` 两夹精确文件对（支持自查、降阈值加载更多）；`find_dupes` 全库投票 + 结构剔除（同夹/直接父子/大型根目录）+ 广播型通用素材剪枝。
- **失效索引核对与更新**：按父目录 `os.scandir` 批量核对（实测 26.8 万条索引约 0.9 秒）；改名/移动只改 `files.path` 保留向量，默认 `dry_run` 预览；清理失效索引只删库记录，不动磁盘文件。
- **网页管理端**：`web/index.html` 提供索引状态、任务分阶段进度、目录/集合/排除集管理、错误列表、按需缩略图与「打开 / 定位 / 复制路径」。

![后端网页管理端](docs/images/10-backend-web.png)

**主要 HTTP API**

| 方法与路径 | 用途 |
|---|---|
| `GET /api/stats` | 统计、模型状态、任务进度 |
| `POST /api/search` | 以图 / 文字 / 路径搜图 |
| `POST /api/file_match` | 单个图片或视频查库（按文件聚合） |
| `POST /api/folder_order` | 文件夹内媒体相似排序 |
| `POST /api/folder_match` / `folder_match_more` | 多处相似文件夹 / 两夹精确文件对 |
| `POST /api/find_dupes` + `GET /api/find_dupes/poll` | 全库相似资源发现（异步 token） |
| `GET /api/thumb/{frame_id}` | 按需生成帧缩略图（帧不落盘） |
| `GET/POST/DELETE /api/sources` | 来源目录管理与单目录增量复查 |
| `GET/POST/DELETE /api/collections`、`/api/exclude_sets` | 搜索集合与路径排除集 |
| `POST /api/missing/quick`、`/api/missing/update`、`/api/missing/purge` | 失效索引核对、同步、清理 |
| `POST /api/job/incr`、`/api/job/folder`、`/api/job/{kind}` | 增量复查 / 单夹更新 / 建立索引与全量重扫 |

---

## 二、技术栈与目录结构

| 层次 | 选型 |
|---|---|
| 桌面客户端 | PySide6 + Pillow + send2trash / winshell（Windows） |
| Web / API | FastAPI + Uvicorn，原生单页 HTML/JS |
| 语义模型 | Chinese-CLIP ViT-B/16（transformers + PyTorch） |
| 元数据 | SQLite（`backend/data/drecall.db`） |
| 向量存储 | fp16 memmap（`backend/data/index/vecs.f16`）+ 分块精确余弦（无 ANN 依赖） |
| 视频处理 | ffmpeg / ffprobe，MP4 关键帧索引直读快路径 |

```text
BBQDrecall/
├── README.md                    # 本文（GitHub + CSDN 通用）
├── LICENSE                      # Apache-2.0
├── SECURITY.md
├── docs/images/                 # 10 张真实界面截图（已打码）+ 架构图
├── backend/                     # 子项目 2 · Drecall 检索后端
│   ├── app/                     # 17 个后端模块（main/config/db/embed/index/search/ingest/...）
│   ├── web/index.html           # 网页管理端
│   ├── tools/                   # 离线冒烟与回归测试（合成语料）
│   ├── config.example.yaml      # 配置模板（复制为 config.yaml 使用）
│   ├── requirements.txt
│   └── run.bat
└── client/                      # 子项目 1 · sortFile 桌面客户端
    ├── main.py
    ├── sortfile/                # app / core / pages / ui
    ├── requirements.txt
    ├── run.bat                  # 转交 VBS 无窗口启动
    └── start_sortFile.vbs
```

---

## 三、快速开始

**环境要求**：Python 3.10+；Windows 桌面客户端需 PySide6；后端索引视频需安装 `ffmpeg` / `ffprobe` 并加入 `PATH`。有 NVIDIA GPU 时后端推理更快，无 GPU 可切 CPU。

### 1. 启动后端

```bash
cd backend
python -m venv .venv
.venv\Scripts\activate

# 安装 PyTorch（按本机 CUDA 版本选择，CPU 版见 pytorch.org）
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu124
pip install -r requirements.txt
# 国内下载模型可选：pip install modelscope

copy config.example.yaml config.yaml
python -m app.fetch_model         # 自动尝试 ModelScope → hf-mirror → Hugging Face
python -m app.main                # 或双击 run.bat
```

编辑 `backend/config.yaml` 的 `sources` 填入要索引的目录；无 GPU 时把 `model.device` 改为 `cpu`、`video.hwaccel` 改为 `none`、`batch_size` 调到 `4~8`。启动后网页端地址：`http://127.0.0.1:8787`。

### 2. 启动桌面客户端

```bash
cd client
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python main.py                    # 或双击 run.bat / start_sortFile.vbs（无黑框）
```

客户端默认连接 `http://127.0.0.1:8787`；「启动脚本」默认自动定位同仓库的 `backend/run.bat`，点「启动后端」即可一键拉起服务。

### 3. 运行测试（可选）

```bash
cd backend
python -m tools.test_scan_cache
python tools/test_keyframe_direct.py
python -m tools.smoke            # 离线端到端冒烟，自动生成合成语料，不碰主索引
```

---

## 四、注意事项（重要）

### 1. 安全与隐私

- 后端默认**只监听 `127.0.0.1:8787` 且没有任何鉴权**，接口可读取、打开、定位本机文件。**严禁**把 `server.host` 改为 `0.0.0.0` 或暴露到局域网/公网；如需远程访问，请自行加反向代理、HTTPS 与认证。
- 以下文件含个人目录或整理历史，**已在 `.gitignore` 中忽略，提交前务必核对**：`backend/config.yaml`、客户端 `client/sortfile/sortFile_prefs.json`、`client/sortfile/sortFile_history/`、`client/*.log`、所有 `shots*/` 截图。
- 本项目不需要任何云端 API Key；索引只保存在本机，仅下载模型时会访问模型仓库。本文界面配图取自真实运行截图，已对路径、文件名、目录名、磁盘容量、硬件型号与缩略图画面做马赛克打码，不含可识别的个人信息。

### 2. 性能与硬件

- 首次加载模型约十几秒；显存紧张时下调 `model.batch_size` 与 `ingest.video_workers`，无 CUDA 时把 `model.device` 设为 `cpu`、`video.hwaccel` 设为 `none`。
- 向量检索采用精确余弦，耗时随规模线性增长；实测 50 万向量单次查询约 0.1~0.3 秒，适合个人单机库。大批量首次建索引可分批加入目录、逐目录增量复查，中途可随时中断续跑。

### 3. 索引一致性

- **目录 mtime 缓存的盲区**：文件内容被「原地覆盖写」时，所在目录 mtime 不动，增量扫描可能漏掉；请使用「全量重扫」兜底。
- **不要随手清空失效索引**：外接硬盘未插、盘符变更都会让整批文件暂时「消失」，自动清理会白扔几小时的索引；清理必须手动确认。
- 「更新现有索引」靠「大小完全相同 + 修改时间差 ≤ 1 秒 + 媒体类型一致」推断改名/移动，务必先查看 `dry_run` 预览清单再应用。

### 4. 文件安全与客户端特有行为

- 检索、排序、相似发现均为**只读**，不修改或删除媒体文件；「清理失效索引」「清空全部索引」删除的也只是数据库记录与向量，不删源文件。
- 「整理文件夹」会**移动/重命名文件**并产生整理快照，支持一键逆序还原；首次使用请先在少量测试目录上验证，并自行备份重要资料。
- 「监听重命名」只处理主干为 `download` 的文件并改成 UUID 名称，不判断文件内容；不要把它指向正在被其他程序写入的工作目录。
- 语义相似度与 pHash 只是辅助判断，**请勿仅凭程序给出的相似度直接批量删除原件**，人工确认后再操作。

### 5. 视频与模型依赖

- 视频索引依赖外部 `ffmpeg` / `ffprobe`；MP4 关键帧直读快路径在读不到索引或解码异常时会静默回退常规路径，不会崩溃但速度下降。
- 单视频入库帧数受 `video.max_frames`（默认 120）与 `video.interval`（默认 0.5 秒）约束；超长视频按上限均摊全片，细节可能稀疏。
- 模型需从 ModelScope / Hugging Face / hf-mirror 下载，权重与代码许可以各上游仓库为准；离线环境请提前放置模型文件到 `backend/models/chinese-clip-vit-base-patch16/`。
- Windows 路径大小写不敏感，而 SQLite 中 `files.path` 保留原始大小写、索引键可能为小写，相关查询已做大小写归一化；二次开发时请留意。

---

## 五、免责声明

本项目仅供**学习研究与技术交流**使用，请勿用于：

- 未经授权下载、传播、复制或分发他人受版权保护的内容；
- 任何侵犯他人知识产权、隐私权或违反所在地区法律法规的用途；
- 商业用途或未经授权二次分发。

使用者需自行承担因不当使用产生的一切法律责任。媒体文件的版权归原作者所有；如需使用相关素材，请先取得合法授权。项目按「现状」提供，不附带任何明示或默示担保。

---

## 六、协议与致谢

- 本项目代码采用 [Apache License 2.0](LICENSE) 开源。
- 语义编码依赖 [Chinese-CLIP](https://github.com/OFA-Sys/Chinese-CLIP)（OFA-Sys/chinese-clip-vit-base-patch16），版权与许可归原作者所有。
- 视频处理依赖 [FFmpeg](https://ffmpeg.org/)，其余依赖见 `backend/requirements.txt` 与 `client/requirements.txt`。

当前版本：`v0.1.0`。欢迎通过 Issue 反馈复现步骤与期望行为，通过 Fork + PR 参与改进；个人项目按「尽力而为」原则维护，不承诺固定响应时效。
