"""Summarise saved shadow-agent forecasts; no network calls or trade actions."""
import argparse
from collections import Counter
from datetime import date
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config.settings import load_settings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--date', type=date.fromisoformat, required=True)
    args = parser.parse_args()
    root = load_settings().storage.data_path() / 'shadow_agents' / str(args.date)
    documents, invalid = [], 0
    for path in sorted(root.glob('cycle-*.json')):
        try:
            documents.append(json.loads(path.read_text(encoding='utf-8')))
        except (ValueError, OSError):
            invalid += 1
    result = {'date': str(args.date), 'mode': 'SHADOW_ONLY', 'reports': len(documents),
              'unreadable_reports': invalid,
              'challenger_statuses': dict(Counter(d['challenger']['status'] for d in documents)),
              'horizons': {}, 'note': 'Untrained random-walk baseline. Overlapping forecasts are not independent; no trading edge or P&L inferred.'}
    for horizon in (15, 30, 60):
        forecasts = [f for d in documents for f in d['prediction'].get('forecasts', [])
                     if f['horizon_minutes'] == horizon]
        scored = [f['evaluation'] for f in forecasts if f['evaluation']['status'] == 'SCORED']
        result['horizons'][str(horizon)] = {'issued': len(forecasts), 'scored': len(scored),
            'pending': sum(f['evaluation']['status'] == 'PENDING' for f in forecasts),
            'observed_range_coverage': sum(s['inside_range'] for s in scored)/len(scored) if scored else None,
            'mean_absolute_point_error': statistics.mean(s['absolute_point_error'] for s in scored) if scored else None}
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
