"""
全局配置模块

集中管理采集工具的所有可调参数: 平台、反爬、数据库、Web 服务等。
支持通过 config.local.yaml 覆盖默认值 (config.local.yaml 已在 .gitignore 中忽略)。
"""

from __future__ import annotations

import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

try:
    import yaml  # 可选依赖, 缺失时使用默认配置
except ImportError:  # pragma: no cover
    yaml = None


# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------
PROJECT_ROOT: Path = Path(__file__).resolve().parent
DATA_DIR: Path = PROJECT_ROOT / "data"
RUNTIME_DIR: Path = DATA_DIR / "runtime"
EXPORT_DIR: Path = PROJECT_ROOT / "exports"
LOG_DIR: Path = PROJECT_ROOT / "logs"

for _p in (DATA_DIR, RUNTIME_DIR, EXPORT_DIR, LOG_DIR):
    _p.mkdir(parents=True, exist_ok=True)

DB_PATH: Path = RUNTIME_DIR / "history.sqlite3"
SAMPLE_PRODUCTS: Path = DATA_DIR / "sample_products.json"
SAMPLE_RESULT: Path = DATA_DIR / "sample_result.json"

VERSION_FILE: Path = PROJECT_ROOT / "VERSION"


def read_version() -> str:
    """读取当前版本号, 文件不存在时返回 0.0.0"""
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip() or "0.0.0"
    except FileNotFoundError:
        return "0.0.0"


# ---------------------------------------------------------------------------
# 配置数据类
# ---------------------------------------------------------------------------
@dataclass
class CrawlConfig:
    """爬虫与反爬配置"""

    # 每关键词每平台抓取条数
    limit_per_platform: int = 30
    # 请求间隔随机区间 (秒)
    request_delay_min: float = 2.0
    request_delay_max: float = 5.0
    # 失败重试次数
    max_retries: int = 3
    # 退避基数 (秒), 第 n 次重试等待 base * 2^n
    backoff_base: float = 1.5
    # 请求超时 (秒)
    request_timeout: int = 15
    # 是否启用代理池 (默认关闭, 避免无可用代理时全部失败)
    enable_proxy_pool: bool = False
    # 代理池文件路径 (每行一个 http://ip:port)
    proxy_pool_file: str = str(PROJECT_ROOT / "proxy_pool.txt")
    # 是否在 requests 失败时回退到 playwright 浏览器
    enable_playwright_fallback: bool = True
    # 是否启用 Cookie 池
    enable_cookie_pool: bool = False
    cookie_dir: str = str(PROJECT_ROOT / "cookies")
    # 请求失败时是否回退到 Mock 数据 (保证演示可用)
    fallback_to_mock: bool = True
    # 回退到 Mock 时, 是否把 Mock 商品并入清洗/对比结果
    # False (默认): Mock 数据仅标记在 raw_results.used_mock, 不进入商品列表,
    #   避免模拟价格被当成真实报价参与"最低价/性价比推荐"。
    # True: 保持旧行为 (Mock 数据混入结果), 仅建议在演示/离线场景开启。
    include_mock_in_results: bool = False
    # 真实爬虫最大尝试时长 (秒), 超时则回退 Mock
    real_crawl_timeout: int = 60
    # 苏宁价格接口城市码 (影响地区报价与可售性, 025 = 南京)
    suning_city_code: str = "025"


@dataclass
class DBConfig:
    """SQLite 配置"""

    path: str = str(DB_PATH)
    # 历史保留天数, 0 表示永久保留
    retention_days: int = 0
    # 是否启用 WAL 模式 (Write-Ahead Logging), 提升并发读写性能
    enable_wal: bool = True


@dataclass
class WebConfig:
    """Web 服务配置"""

    # 默认绑定 127.0.0.1, 避免暴露到公网 (安全风险)
    host: str = "127.0.0.1"
    port: int = 8765
    # 后台采集任务最大并发数
    max_concurrent_tasks: int = 3


@dataclass
class AppConfig:
    """应用总配置"""

    crawl: CrawlConfig = field(default_factory=CrawlConfig)
    db: DBConfig = field(default_factory=DBConfig)
    web: WebConfig = field(default_factory=WebConfig)
    # 平台标识 -> 中文名
    platforms: dict[str, str] = field(
        default_factory=lambda: {
            "jd": "京东",
            "taobao": "淘宝",
            "pdd": "拼多多",
            "suning": "苏宁易购",
        }
    )
    # 性价比推荐数量
    recommend_top_n: int = 5
    # GitHub 仓库 (用于自动更新检查)
    github_repo: str = "price-comparator-tracker"
    github_owner: str = ""  # 留空, 由 updater 自动检测

    def to_dict(self) -> dict:
        return asdict(self)


# 单例
_config: AppConfig = AppConfig()

# 配置加载锁: 防止多线程 (Web 后台采集任务) 并发首次加载时重复解析同一个文件
_load_lock = threading.Lock()
# 已尝试加载过的配置路径, 避免重复加载与递归调用
_loaded_paths: set[str] = set()


def get_config() -> AppConfig:
    """
    获取全局配置实例

    首次调用时会自动加载项目根目录下的 config.local.yaml (若存在),
    使用户在文档中看到的 "创建 config.local.yaml 即自动生效" 的行为真正成立。
    """
    _ensure_local_config_loaded()
    return _config


def _ensure_local_config_loaded() -> None:
    """确保 config.local.yaml 已被加载 (幂等, 线程安全)"""
    default_path = str(PROJECT_ROOT / "config.local.yaml")
    if default_path in _loaded_paths:
        return
    with _load_lock:
        # 双检: 其它线程可能已加载完成
        if default_path in _loaded_paths:
            return
        # 先登记再加载, 避免 load_local_config -> get_config 递归时死锁/重复加载
        _loaded_paths.add(default_path)
        try:
            load_local_config()
        except Exception as e:  # pragma: no cover - 配置文件损坏不应导致程序无法启动
            print(f"[config] 加载 config.local.yaml 失败, 已忽略: {e}")


def load_local_config(path: str | None = None) -> AppConfig:
    """
    从 config.local.yaml 加载用户自定义配置覆盖默认值

    Args:
        path: 配置文件路径, 默认使用项目根目录下 config.local.yaml

    Returns:
        更新后的 AppConfig 实例
    """
    cfg_path = Path(path) if path else PROJECT_ROOT / "config.local.yaml"
    if not cfg_path.exists() or yaml is None:
        return _config

    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        print(f"[config] 解析 {cfg_path} 失败, 忽略该文件: {e}")
        return _config

    if not isinstance(raw, dict):
        print(f"[config] {cfg_path} 顶层结构不是映射, 已忽略")
        return _config

    # 简单平铺覆盖 (不递归, 仅顶层 + 已知子项)
    for section, target in (("crawl", _config.crawl), ("db", _config.db), ("web", _config.web)):
        values = raw.get(section)
        if not isinstance(values, dict):
            continue
        for k, v in values.items():
            if hasattr(target, k):
                setattr(target, k, _coerce(getattr(target, k), v))
    if "recommend_top_n" in raw:
        _config.recommend_top_n = int(raw["recommend_top_n"])
    return _config


def _coerce(current: Any, value: Any) -> Any:
    """
    按当前默认值的类型转换配置值

    YAML 里的 ``limit_per_platform: 10`` 会被解析为 int, 但 ``request_timeout: "12"``
    会解析为 str; 直接赋值会让后续比较 (如 ``timeout > 0``) 抛 TypeError。
    这里按默认值的类型做一次安全转换, 转换失败时保留原值。
    """
    if isinstance(current, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(current, int) and not isinstance(current, bool):
        try:
            return int(value)
        except (TypeError, ValueError):
            return current
    if isinstance(current, float):
        try:
            return float(value)
        except (TypeError, ValueError):
            return current
    if isinstance(current, str):
        return str(value)
    return value


__all__ = [
    "DATA_DIR",
    "DB_PATH",
    "EXPORT_DIR",
    "LOG_DIR",
    "PROJECT_ROOT",
    "RUNTIME_DIR",
    "SAMPLE_PRODUCTS",
    "SAMPLE_RESULT",
    "AppConfig",
    "CrawlConfig",
    "DBConfig",
    "WebConfig",
    "get_config",
    "load_local_config",
    "read_version",
]
