"""Read-only check of the configured news adapter; no AI, email or orders."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config.settings import load_settings
from app.market_data.news import NewsService
from app.utils.runtime_status import write_status
from app.utils.time_utils import now_ist


def main():
    settings = load_settings()
    service = NewsService(settings)
    try:
        service.refresh()
        result = service.snapshot(now_ist())
        path = settings.storage.data_path() / "api_checks" / "upstox_news_integration.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_status(path, result)
        print(json.dumps({key: value for key, value in result.items() if key != "articles"}, indent=2))
        print(f"Recent articles: {len(result['articles'])}; report: {path.name}")
        return 0 if result["status"] in {"AVAILABLE", "NO_RECENT_NEWS"} else 1
    finally:
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())
