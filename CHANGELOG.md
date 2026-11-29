# 更新日志

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [0.3.0] - 2026-11-30

### 新增

- `doctor` 新增「开发者镜像（DDI）」挂载检查，并在发现 iOS < 17 设备时给出明确版本支持提示
- 新增 `devices` 子命令，列出当前已连接设备名称、型号、系统版本与 UDID
- 新增 `mount` 子命令，支持一键自动下载并挂载开发者镜像
- `doctor` 新增 `--redact` 参数，自动隐藏设备名称与 UDID 并输出脱敏环境摘要，方便一键提交 Issue
- `set` 与 `convert` 新增 `--lnglat` 参数，直接适配高德/百度坐标拾取器的「经度,纬度」顺序
- `hold_location` 与 `play_gpx` 接入 DTX 通道断线监听（`wait_disconnected`），拔线或隧道断开立即报错提示而非静默挂起；主动按 Ctrl+C 退出前兜底调用 `clear()`
- `play` 播放轨迹时逐点输出当前进度，播完后提示已保持终点定位
- 新增 GitHub Issue 表单模板（`.github/ISSUE_TEMPLATE/`）与仓库 Topics

### 变更

- `doctor` 在多台设备同时连接时直接列出各台设备 UDID 并引导使用 `ioslocgo devices` / `--udid`
- 扩展 CI 上游兼容性检查以覆盖镜像挂载与断线监听相关 API

## [0.2.0] - 2026-11-29

### 新增

- `doctor`、`set`、`play`、`clear`、`enable-devmode` 支持 `--udid` 参数，多台设备连接时可精确指定目标设备
- `set` 与 `convert` 支持逗号分隔坐标写法（如 `30.259150,120.151450`）
- 新增 `validate_coords` 校验 NaN/无穷大与经纬度越界，并对高德/百度「经度,纬度」写反场景给出明确提示
- `play` 支持 `--source`（可转换 GCJ-02 / BD-09 GPX 轨迹）与 `--skip-check`，同时支持 `<rtept>` 路线点回退读取
- 补充 `preflight` 与 `location` 模块的完整单元测试

### 变更

- CLI 保持型命令先提示「正在连接设备并建立隧道...」，真正下发成功后才输出「已下发模拟定位」并进入保持状态
- `play` 改用自研异步播放循环与 `load_gpx_points`，播放前提前校验文件与坐标系，并在长间隔等待期间即时响应 `Ctrl+C`
- 优化多设备连接时的自检提示，并将示例与测试坐标统一替换为公开地标
- 更新 README 安装指引为当前可用的 GitHub / 源码安装方式
- 升级 CI 至 Actions v7，改为标准依赖安装并新增每月上游 `pymobiledevice3` API 兼容性巡检

### 修复

- 修复 `play --randomness` 文档按秒描述但底层按毫秒处理的单位不一致 Bug，以及负随机偏移可能产生负等待时间的问题
- 修复 `--rsd` 传入非数字端口或超范围端口时抛出原始 `ValueError` 的问题
- 修复 `preflight` 与 `enable-devmode` 中未关闭 `lockdownd` 会话以及多设备下 `check_developer_mode` 未按目标 UDID 查询的 Bug
- 修复 `haversine_meters` 在极端对径点可能因浮点舍入误差抛出 `ValueError` 的边界问题
- 修复无控制台环境下全局 `xonsh` pytest 插件导致的测试启动崩溃

## [0.1.0] - 2026-09-30

首个版本。在 iPhone 15 / iOS 27.0 / Windows 11 上实测通过。

### 新增

- `set` 命令下发并保持模拟定位，明确以前台进程持有 DVT 通道
- 隧道在进程内自动建立，无需管理员权限，也不必手动复制 RSD 地址
  （基于 pymobiledevice3 的用户态网络栈，要求 iOS 17.4 以上）
- `--rsd` 保留为可选参数，供 iOS 17.0-17.3 连接手动建立的提权隧道
- `doctor` 环境自检，逐项检查 Apple 驱动服务、设备配对、开发者模式，失败时给出中文修复指引
- `convert` 独立的坐标系转换，不连接设备
- `clear` 清除模拟定位
- `play` 按 GPX 轨迹连续移动
- `enable-devmode` 触发开发者模式菜单显示并尝试启用，对锁屏密码冲突给出明确说明
- GCJ-02 / BD-09 到 WGS-84 的转换，迭代逼近，往返误差小于 1 厘米
- `--rsd` 兼容多种粘贴格式：`"地址 端口"`、`"地址,端口"`、直接粘贴 start-tunnel 的输出
