"""配置加载工具"""
import os
import re
import yaml
from pathlib import Path
from loguru import logger


def load_config(path: str = None) -> dict:
    """加载配置文件，支持环境变量替换"""
    if path is None:
        from utils.paths import get_config_path
        path = str(get_config_path("config.yaml"))
    with open(path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    def replace_env_vars(match):
        var = match.group(1)
        value = os.environ.get(var, "")
        if os.environ.get("MDC_AUTH_MODE") == "browser" and var in {
                "MELTWATER_USERNAME", "MELTWATER_PASSWORD", "MELTWATER_SEARCH_ID"}:
            return ""
        if not value:
            logger.warning(f"Environment variable {var} not set")
        return value

    def substitute(value):
        if isinstance(value, str):
            return re.sub(r'\$\{(\w+)\}', replace_env_vars, value)
        if isinstance(value, dict):
            return {key: substitute(item) for key, item in value.items()}
        if isinstance(value, list):
            return [substitute(item) for item in value]
        return value

    return substitute(config)
