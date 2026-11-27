#!/usr/bin/env python3
"""Serve the live weight-training dashboard on this computer's loopback address."""
import argparse
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from train_weights import deadline, genome_id, prepare_population


PAGE = Path(__file__).with_name('weight_progress.html')
PROFILE_ID = re.compile(r'[a-f0-9]{64}')
GENERATION = re.compile(r'[1-9][0-9]{0,8}')
RECENT_ROUNDS = 16


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def numbered_files(directory):
    return {
        int(path.stem): path
        for path in directory.glob('*.json')
        if path.stem.isascii() and path.stem.isdecimal() and int(path.stem) > 0
    }


def log_records(path):
    try:
        with path.open('rb') as log:
            for line in log:
                if not line.endswith(b'\n'):
                    break
                try:
                    record = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(record, dict):
                    yield record
    except FileNotFoundError:
        pass


def last_modified(paths):
    timestamps = []
    for path in paths:
        try:
            timestamps.append(path.stat().st_mtime)
        except FileNotFoundError:
            continue
    return max(timestamps, default=0)


def iso_time(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp else None


def round_key(record):
    return (
        record['generation'], record['phase'], tuple(record['profiles']),
        tuple((game.get('seed'), tuple(game.get('order', []))) for game in record['games']),
    )


class TrainingRun:
    def __init__(self, directory, *, until=None, archival=False):
        self.directory = directory
        self.until = until
        self.archival = archival
        self.manifest = directory / 'training.json'
        self.checkpoint = directory / 'checkpoint.json'
        self.log = directory / 'train.log'
        self.holdout_manifest = directory / 'holdout-primary' / 'evaluation.json'
        self.holdout_summary = directory / 'holdout-primary' / 'summary.json'

    def holdout(self):
        manifest = read_json(self.holdout_manifest)
        if manifest is None:
            return None
        summary = read_json(self.holdout_summary) or {}
        return {
            'games': summary.get('games', 0),
            'expected_games': 2 * len(manifest['seeds']),
            'hikari_wins': summary.get('hikari_wins', 0),
            'main_wins': summary.get('main_wins', 0),
            'draws': summary.get('draws', 0),
            'hikari_win_rate': summary.get('hikari_win_rate'),
            'seconds': manifest['seconds'],
            'threads': manifest['threads'],
            'jobs': manifest['jobs'],
        }

    def profile(self, identity):
        if not isinstance(identity, str) or PROFILE_ID.fullmatch(identity) is None:
            return None
        weights = read_json(self.directory / 'profiles' / f'{identity}.json')
        return weights if weights is not None and genome_id(weights) == identity else None

    def history(self):
        files = numbered_files(self.directory / 'generations')
        return {
            number: record for number, path in sorted(files.items())
            if (record := read_json(path)) is not None and record.get('generation') == number
        }

    def lineage_state(self, number, baseline, settings, history, checkpoint):
        if checkpoint.get('generation') == number - 1:
            return checkpoint

        if number == 1:
            initial = settings.get('initial_weights')
            # The first generation of a warm start depends on actual validation.
            if initial is not None and initial != baseline:
                for record in log_records(self.log):
                    if 'initial_wld' in record:
                        wins, losses, draws = record['initial_wld']
                        champion = initial if wins > (wins + losses + draws) / 2 else baseline
                        return {'generation': 0, 'champion': champion, 'elites': [initial], 'stall': 0}
                return None
            return {'generation': 0, 'champion': baseline, 'elites': [], 'stall': 0}

        previous = history.get(number - 1)
        if previous is None:
            return None
        champion = self.profile(previous.get('champion'))
        elites = [self.profile(item['profile']) for item in previous['ranking'][:3]]
        if champion is None or any(elite is None for elite in elites):
            return None
        last_promotion = max((index for index, record in history.items()
                              if index < number and record.get('promoted')), default=0)
        return {
            'generation': number - 1, 'champion': champion, 'elites': elites,
            'stall': number - 1 - last_promotion,
        }

    def lineage(self, number, *, manifest=None, history=None, checkpoint=None):
        saved = read_json(self.directory / 'lineage' / f'{number:06}.json')
        if history is None:
            history = self.history()
        record = history.get(number, {})
        if saved is None:
            if manifest is None:
                manifest = read_json(self.manifest) or {}
            if checkpoint is None:
                checkpoint = read_json(self.checkpoint) or {}
            settings = manifest.get('settings', {})
            baseline = manifest.get('baseline')
            if baseline is None or 'seed' not in settings or 'population' not in settings:
                return None
            state = self.lineage_state(number, baseline, settings, history, checkpoint)
            if state is None:
                return None
            args = argparse.Namespace(seed=settings['seed'], population=settings['population'])
            ranked = {item['profile'] for item in record.get('ranking', [])}
            # Older pilot runs used three mutation rates. Accept a replay only
            # when the persisted profiles agree with its complete population.
            for legacy in (self.archival, not self.archival):
                _, candidate, _ = prepare_population(args, state, baseline, legacy_rates=legacy)
                identities = {child['id'] for child in candidate['children']}
                if ranked and ranked != identities:
                    continue
                if all(self.profile(identity) is not None for identity in identities):
                    saved = candidate
                    break
            if saved is None:
                return None

        results = {}
        for rank, item in enumerate(record.get('ranking', []), 1):
            results[item['profile']] = {
                'rank': rank, 'baseline_wld': item['baseline_wld'],
                'baseline_score': item['baseline_score'], 'league_score': item['league_score'],
                'champion': item['profile'] == record.get('champion'),
            }
        for item in record.get('validation', []):
            result = results.setdefault(item['profile'], {})
            result['validation_wld'] = item.get('wld', item.get('wdl'))
            result['validation_score'] = item['score']
        return {**saved, 'results': results}

    def progress(self):
        manifest = read_json(self.manifest) or {}
        checkpoint = read_json(self.checkpoint) or {}
        history = self.history()
        completed = max(max(history, default=0), checkpoint.get('generation', 0))
        known_lineages = set(numbered_files(self.directory / 'lineage'))
        rounds = {}
        last_event = None
        for event in log_records(self.log):
            last_event = event
            if 'phase' in event and 'games' in event and isinstance(event['games'], list):
                rounds[round_key(event)] = event

        status = 'running'
        log_finished = last_event is not None and last_event.get('status') == 'finished'
        latest_lineage = self.directory / 'lineage' / f'{completed + 1:06}.json'
        resumed = last_modified([latest_lineage]) > last_modified([self.log])
        if self.archival or (log_finished and not resumed):
            status = 'finished'
        elif self.until is not None and datetime.now(timezone.utc).timestamp() >= self.until:
            status = 'deadline'

        generation = max(completed, max(known_lineages, default=0),
                         max((round_['generation'] for round_ in rounds.values()), default=0))
        if status == 'running':
            generation = max(generation, completed + 1)

        lineages = set(history).union(known_lineages)
        if generation == completed + 1 and generation not in lineages:
            if self.lineage(generation, manifest=manifest, history=history, checkpoint=checkpoint):
                lineages.add(generation)
        if self.archival:
            lineages = {number for number in lineages if number <= completed}

        played = {
            (round_['generation'], round_['phase'], tuple(round_['profiles']),
             game.get('seed'), tuple(game.get('order', [])))
            for round_ in rounds.values() if round_['generation'] > completed
            for game in round_['games']
        }
        committed_games = max(checkpoint.get('games', 0),
                              history.get(completed, {}).get('total_games', 0))
        recent = list(rounds.values())[-RECENT_ROUNDS:]
        if not recent and self.archival and completed in history:
            recent = [
                {'generation': completed, 'phase': 'baseline', 'wld': item['baseline_wld'],
                 'profiles': [item['profile'], genome_id(manifest['baseline'])], 'games': []}
                for item in history[completed]['ranking']
            ][-RECENT_ROUNDS:]

        last_write = last_modified([
            self.manifest, self.checkpoint, self.log, latest_lineage,
            self.directory / 'generations' / f'{completed:06}.json',
            self.holdout_manifest, self.holdout_summary,
        ])
        history_summary = []
        for number, record in history.items():
            item = {key: record[key] for key in
                    ('generation', 'validation_score', 'promoted', 'total_games')}
            for validation in record.get('validation', []):
                if validation['profile'] == record['champion'] and (
                    counts := validation.get('wld', validation.get('wdl'))
                ) is not None:
                    item['validation_wld'] = counts
                    break
            history_summary.append(item)
        snapshot = {
            'settings': manifest.get('settings', {}),
            'deadline': iso_time(self.until),
            'last_updated': iso_time(last_write),
            'status': status,
            'generation': generation,
            'completed_generations': completed,
            'total_games': committed_games + len(played),
            'rounds': recent,
            'history': history_summary,
            'lineage_generations': sorted(lineages),
        }
        holdout = self.holdout()
        if holdout is not None:
            snapshot['holdout'] = holdout
        return snapshot


def handler_for(runs):
    run_choices = [
        {'id': name, 'label': '連続探索' if name == 'continuous' else '初期学習'}
        for name in runs
    ]

    class DashboardHandler(BaseHTTPRequestHandler):
        def write_response(self, status, content, content_type):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(content)

        def send_json(self, payload, status=HTTPStatus.OK):
            self.write_response(status, json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                                'application/json; charset=utf-8')

        def do_GET(self):
            port = self.server.server_port
            if self.headers.get('Host') not in (f'127.0.0.1:{port}', f'localhost:{port}'):
                self.send_json({'error': 'loopback host required'}, HTTPStatus.FORBIDDEN)
                return
            url = urlsplit(self.path)
            if url.path in ('/', '/weight_progress.html'):
                try:
                    page = PAGE.read_bytes()
                except FileNotFoundError:
                    self.send_json({'error': 'dashboard page is not available'}, HTTPStatus.NOT_FOUND)
                    return
                self.write_response(HTTPStatus.OK, page, 'text/html; charset=utf-8')
                return
            if url.path not in ('/api/progress', '/api/lineage'):
                self.send_json({'error': 'not found'}, HTTPStatus.NOT_FOUND)
                return

            query = parse_qs(url.query)
            selected = query.get('run', ['continuous'])[0]
            run = runs.get(selected)
            if run is None:
                self.send_json({'error': 'training run not found'}, HTTPStatus.NOT_FOUND)
                return
            if url.path == '/api/progress':
                snapshot = run.progress()
                self.send_json({**snapshot, 'run': selected, 'runs': run_choices})
                return

            number = query.get('generation', [''])[0]
            if GENERATION.fullmatch(number) is None:
                self.send_json({'error': 'generation must be a positive integer'}, HTTPStatus.BAD_REQUEST)
                return
            number = int(number)
            if run.archival and number not in run.history():
                lineage = None
            else:
                lineage = run.lineage(number)
            if lineage is None:
                self.send_json({'error': 'generation has no verified lineage'}, HTTPStatus.NOT_FOUND)
            else:
                self.send_json(lineage)

        def log_message(self, _format, *args):
            pass

    return DashboardHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True, help='current training run directory')
    parser.add_argument('--history-run', type=Path, help='completed pilot run directory')
    parser.add_argument('--until', type=deadline, help='ISO 8601 deadline with a timezone offset')
    parser.add_argument('--port', type=int, default=8765, help='local HTTP port (0 chooses a free port)')
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error('--port must be between 0 and 65535')
    if not args.run.is_dir() or (args.history_run is not None and not args.history_run.is_dir()):
        parser.error('training run directory does not exist')
    runs = {'continuous': TrainingRun(args.run, until=args.until)}
    if args.history_run is not None:
        runs['pilot'] = TrainingRun(args.history_run, archival=True)
    with ThreadingHTTPServer(('127.0.0.1', args.port), handler_for(runs)) as server:
        print(f'http://127.0.0.1:{server.server_port}/', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
