#!/usr/bin/env python3
"""Evolve Hikari evaluation weights through paired head-to-head self-play."""
import argparse
import concurrent.futures
from contextlib import ExitStack
import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import random
from statistics import median
import subprocess
import time

from versus import Rules, game, summarize_games


# Keep unused coefficients and the T-spin evaluation switch outside mutation.
FIXED_FIELDS = {'bridge', 'cavities_move', 'fin_hole', 'overhangs_move', 'no_tspin'}
SCALE_FLOOR = {
    'bump_sum_sq': 5, 'cavities_sq': 5, 'covered_cells_sq': 1,
    'danger': 8, 'move_time': 2, 'overhangs_sq': 2,
    'placement_height': 12, 'row_transitions': 5,
}
TRAIN_SEED_LIMIT = 1 << 48
VALIDATION_START = 1 << 49
FINAL_START = 1 << 50


class DeadlineReached(Exception):
    pass


def atomic_save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def genome_id(weights):
    return hashlib.sha256(json.dumps(weights, sort_keys=True).encode()).hexdigest()


def profile_path(directory, weights):
    digest = genome_id(weights)
    path = directory / (digest + '.json')
    if not path.exists():
        atomic_save(path, weights)
    return path


def crossover(a, b, rng):
    origins = {key: rng.choice((0, 1)) for key in a}
    return {key: (a, b)[origin][key] for key, origin in origins.items()}, origins


def mutate(weights, baseline, sigma, rng, *, probability=.35, well_probability=.25):
    child = dict(weights)
    for key, value in weights.items():
        if key in FIXED_FIELDS:
            continue
        if key == 'well_x':
            child[key] = [
                max(-2000, min(2000, round(v + rng.gauss(0, sigma * 150))))
                if rng.random() < well_probability else v for v in value
            ]
            continue
        if rng.random() < probability:
            scale = max(abs(baseline[key]), SCALE_FLOOR.get(key, 40))
            limit = min(10000, max(abs(baseline[key]) * 4, scale * 5))
            delta = rng.gauss(0, sigma * scale)
            child[key] = max(-limit, min(limit, round(value + delta)))
    return child


def play(args, number, seed, candidate, opponent, batches, replay=None, realtime=False):
    def check_deadline():
        if time.time() >= until:
            raise DeadlineReached

    until = getattr(args, 'until', None)
    if until is not None:
        check_deadline()
    command = [str(args.engine), 'tbp', '--threads', str(args.threads)]
    if args.max_nodes is not None:
        command += ['--max-nodes', str(args.max_nodes)]
    if not realtime:
        command += ['--batches-per-move', str(batches), '--batch-size', str(args.batch_size)]
    commands = {
        'hikari': command + ['--weights', str(candidate)],
        'main': command + ['--weights', str(opponent)],
    }
    options = argparse.Namespace(countdown=args.countdown if realtime else 0,
                                 seconds=args.seconds, main=True)
    order = ['main', 'hikari'] if number % 2 else ['hikari', 'main']
    rules = Rules(args.rules)
    try:
        result = game(options, number, seed, order, commands, rules, replay, virtual=not realtime,
                      check_deadline=check_deadline if until is not None else None,
                      measure_search=realtime)
        result.pop('events')
        return result
    except DeadlineReached:
        raise
    except Exception as error:
        raise RuntimeError(f'game {number}, seed {seed}, {candidate} vs {opponent}: {error}') from error
    finally:
        rules.close()


def schedule(pool, args, candidate, opponent, seeds, batches, replay=None, realtime=False):
    return [
        pool.submit(play, args, 2 * index + side, seed, candidate, opponent, batches, replay, realtime)
        for index, seed in enumerate(seeds)
        for side in range(2)
    ]


def validate(pool, args, candidate, baseline, seeds):
    if args.validation_realtime:
        validation = argparse.Namespace(**vars(args))
        validation.seconds = args.validation_seconds
        validation.countdown = 3
        return schedule(pool, validation, candidate, baseline, seeds, None, realtime=True)
    budgets = (args.validation_batches, args.validation_high_batches or args.validation_batches)
    return [
        pool.submit(play, args, 2 * index + side, seed, candidate, baseline, budgets[index % 2])
        for index, seed in enumerate(seeds)
        for side in range(2)
    ]


def results(futures):
    return [future.result() for future in futures]


def score(games):
    return sum(1 if g['winner'] == 'hikari' else .5 if g['winner'] is None else 0
               for g in games) / len(games)


def tally(games):
    return [sum(g['winner'] == name for g in games) for name in ('hikari', 'main', None)]


def attack_margin(games):
    differences = []
    for match in games:
        attack = {player['name']: player['apm'] for player in match['players']}
        differences.append(attack['hikari'] - attack['main'])
    return median(differences)


def collect_match(jobs, number, label, paths):
    games = []
    for start in range(0, len(jobs), 2):
        pair = results(jobs[start:start + 2])
        games.extend(pair)
        if 'search_per_suggestion' in pair[0]['players'][0]:
            print(json.dumps({
                'generation': number, 'phase': label, 'profiles': [path.stem for path in paths],
                'wld': tally(pair), 'games': pair,
            }), flush=True)
    return games


def prepare_population(args, state, baseline, *, legacy_rates=False):
    number = state['generation'] + 1
    rng = random.Random(f'{args.seed}:{number}')
    champion = state['champion']
    elites = state['elites']
    refine = (not legacy_rates and getattr(args, 'realtime_fitness', False)
              and champion != baseline and state['stall'] >= 6)
    sigma = .22 if refine else min(.75, .22 * (1.22 ** min(state['stall'], 7)))
    population = [champion]
    inherited = ['champion']
    for elite in elites:
        if elite not in population:
            population.append(elite)
            inherited.append('elite')
    children = [
        {'id': genome_id(weights), 'kind': kind, 'parents': [genome_id(weights)], 'genes': []}
        for weights, kind in zip(population, inherited)
    ]
    retained = len(population)
    while len(population) < args.population:
        mutation_probability = .35
        well_probability = .25
        if len(population) == args.population - 1:
            parent = baseline
            parents = [baseline]
            origins = dict.fromkeys(baseline, 0)
            rate = .55
        elif refine and len(population) - retained < 2:
            # Keep most of a proven genome while exploring nearby coefficients.
            parent = champion
            parents = [champion]
            origins = dict.fromkeys(champion, 0)
            rate = (.07, .15)[len(population) - retained]
            mutation_probability = .18
            well_probability = .12
        else:
            if refine:
                first = champion
                second = rng.choice([elite for elite in elites if elite != champion] or [baseline])
            else:
                first, second = rng.choices([champion, *elites, baseline], k=2)
            parents = [first, second]
            parent, origins = crossover(first, second, rng)
            rates = (sigma * .55, sigma, sigma * 1.6)
            rate = rng.choice(rates if legacy_rates else (.09, *rates))
        candidate = mutate(parent, baseline, rate, rng, probability=mutation_probability,
                           well_probability=well_probability)
        if candidate not in population:
            population.append(candidate)
            genes = []
            for name, start in parent.items():
                if name in FIXED_FIELDS:
                    continue
                end = candidate[name]
                if isinstance(start, list):
                    genes.extend(
                        {'name': f'{name}[{index}]', 'origin': origins[name],
                         'before': old, 'after': new}
                        for index, (old, new) in enumerate(zip(start, end))
                    )
                else:
                    genes.append({'name': name, 'origin': origins[name], 'before': start, 'after': end})
            children.append({'id': genome_id(candidate), 'kind': 'child',
                             'parents': [genome_id(p) for p in parents], 'genes': genes})
    parent_map = {genome_id(baseline): 'baseline'}
    for elite in elites:
        parent_map.setdefault(genome_id(elite), 'elite')
    if champion != baseline:
        parent_map[genome_id(champion)] = 'champion'
    lineage = {'generation': number, 'parents': [
        {'id': identity, 'kind': kind} for identity, kind in parent_map.items()
    ], 'children': children, 'sigma': sigma, 'local_refinement': refine}
    return population, lineage, rng


def generation(pool, validation_pool, args, state, baseline, profiles, validation_seeds):
    number = state['generation'] + 1
    champion = state['champion']
    population, lineage, rng = prepare_population(args, state, baseline)
    sigma = lineage['sigma']

    seeds = rng.sample(range(TRAIN_SEED_LIMIT), args.pairs)
    base_path = profile_path(profiles, baseline)
    paths = [profile_path(profiles, candidate) for candidate in population]
    lineage_dir = args.output / 'lineage'
    lineage_dir.mkdir(exist_ok=True)
    atomic_save(lineage_dir / f'{number:06}.json', lineage)
    # Compare every genome against the original and against its contemporaries.
    # One match supplies fitness observations to both genomes in the latter case.
    neighbors = list(range(len(population)))
    rng.shuffle(neighbors)
    baseline_jobs = [
        schedule(pool, args, path, base_path, seeds, args.batches_per_move,
                 realtime=args.realtime_fitness)
        for path in paths
    ]
    league_jobs = [
        schedule(pool, args, paths[first], paths[second], seeds, args.batches_per_move,
                 realtime=args.realtime_fitness)
        for first, second in zip(neighbors, neighbors[1:] + neighbors[:1])
    ]
    baseline_games = [
        collect_match(jobs, number, 'baseline', (path, base_path))
        for jobs, path in zip(baseline_jobs, paths)
    ]
    baseline_scores = [
        .5 if candidate == baseline else score(games)
        for candidate, games in zip(population, baseline_games)
    ]
    margins = [attack_margin(games) for games in baseline_games]
    league_scores = [0.] * len(population)
    league_games = [
        collect_match(jobs, number, 'league', (paths[first], paths[second]))
        for jobs, first, second in zip(league_jobs, neighbors, neighbors[1:] + neighbors[:1])
    ]
    for first, second, games in zip(neighbors, neighbors[1:] + neighbors[:1], league_games):
        points = score(games)
        league_scores[first] += points / 2
        league_scores[second] += (1 - points) / 2
    ranking = sorted(
        range(len(population)),
        key=lambda index: (.75 * baseline_scores[index] + .25 * league_scores[index],
                           baseline_scores[index], margins[index]),
        reverse=True,
    )

    validated = set(state.get('validated', []))
    contenders = [index for index in ranking
                  if population[index] not in (champion, baseline)
                  and paths[index].stem not in validated][:args.finalists]
    validation_jobs = [validate(validation_pool, args, paths[index], base_path, validation_seeds)
                       for index in contenders]
    champion_points = state['validation_score']
    promoted = None
    validations = []
    for index, jobs in zip(contenders, validation_jobs):
        games = collect_match(jobs, number, 'validation', (paths[index], base_path))
        points = score(games)
        counts = tally(games)
        validated.add(paths[index].stem)
        entry = {'profile': paths[index].stem, 'score': points, 'wld': counts}
        if args.validation_realtime:
            entry['games'] = games
        validations.append(entry)
        w, loss, draw = counts
        # Require a strict baseline win-rate improvement both against the
        # incumbent's validation score and over the symmetric 50% baseline.
        if points > champion_points and w > loss and w > (w + loss + draw) / 2:
            champion_points = points
            promoted = index
    if promoted is not None:
        champion = population[promoted]
    updated = {
        'generation': number,
        'champion': champion,
        'validation_score': champion_points,
        'stall': state['stall'] + 1 if promoted is None else 0,
        'validated': sorted(validated),
        'elites': [population[index] for index in ranking[:3]],
        'games': state['games'] + 2 * (len(baseline_jobs) + len(league_jobs)) * len(seeds)
                 + 2 * len(contenders) * len(validation_seeds),
    }
    log = {
        'generation': number,
        'train_seeds': seeds,
        'sigma': sigma,
        'ranking': [
            {'profile': paths[index].stem, 'baseline_wld': tally(baseline_games[index]),
             'league_score': league_scores[index], 'baseline_score': baseline_scores[index],
             'baseline_median_apm_margin': margins[index]}
            for index in ranking
        ],
        'league': [
            {'profiles': [paths[first].stem, paths[second].stem], 'wld': tally(games)}
            for first, second, games in zip(neighbors, neighbors[1:] + neighbors[:1], league_games)
        ],
        'validation': validations,
        'champion': profile_path(profiles, champion).stem,
        'validation_score': champion_points,
        'promoted': promoted is not None,
        'total_games': updated['games'],
    }
    return updated, log


def deadline(value):
    try:
        timestamp = datetime.datetime.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error
    if timestamp.utcoffset() is None:
        raise argparse.ArgumentTypeError('include a timezone offset in the deadline')
    return timestamp.timestamp()


def train(args):
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    with (out / 'train.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f'already training in {out}') from error
        train_locked(args)


def train_locked(args):
    out = args.output
    profiles = out / 'profiles'
    profiles.mkdir(exist_ok=True)
    progress = out / 'checkpoint.json'
    history = out / 'generations'
    history.mkdir(exist_ok=True)
    baseline = json.loads(subprocess.check_output([str(args.engine), 'default-weights']))
    initial = None
    if args.initial_weights is not None:
        # Let the engine apply the same schema and bounds checks as at play time.
        subprocess.run([str(args.engine), 'default-weights', '--weights', str(args.initial_weights)],
                       stdout=subprocess.DEVNULL, check=True)
        initial = json.loads(args.initial_weights.read_text())
    base_path = out / 'baseline.json'
    validation_rng = random.Random(args.seed)
    validation_seeds = validation_rng.sample(
        range(VALIDATION_START, FINAL_START), args.validation_pairs
    )
    settings = {key: getattr(args, key) for key in (
        'seed', 'seconds', 'population', 'pairs', 'batches_per_move', 'batch_size',
        'validation_batches', 'validation_pairs',
    )}
    if args.validation_high_batches is not None:
        settings['validation_high_batches'] = args.validation_high_batches
    if args.validation_realtime:
        settings['validation_realtime'] = True
        settings['validation_seconds'] = args.validation_seconds
        settings['validation_jobs'] = args.validation_jobs
    if args.realtime_fitness:
        settings['realtime_fitness'] = True
        settings['countdown'] = args.countdown
        settings['threads'] = args.threads
        settings['jobs'] = args.jobs
    if args.finalists != 2:
        settings['finalists'] = args.finalists
    if args.threads != 1:
        settings['threads'] = args.threads
    if args.max_nodes is not None:
        settings['max_nodes'] = args.max_nodes
    if initial is not None:
        settings['initial_weights'] = initial
    for name in ('engine', 'rules'):
        binary = getattr(args, name)
        settings[name] = hashlib.sha256(binary.read_bytes()).hexdigest()
    manifest = out / 'training.json'
    current = {'settings': settings, 'baseline': baseline, 'validation_seeds': validation_seeds}
    if manifest.exists():
        if json.loads(manifest.read_text()) != current:
            raise ValueError('training settings or binaries differ from this run')
    else:
        atomic_save(base_path, baseline)
        atomic_save(manifest, current)
    state = (json.loads(progress.read_text()) if progress.exists() else
             {'generation': 0, 'champion': baseline, 'validation_score': .5,
              'stall': 0, 'elites': [], 'games': 0})
    if 'validated' not in state:
        state['validated'] = sorted({
            entry['profile']
            for result in history.glob('*.json')
            if result.stem.isdecimal() and int(result.stem) <= state['generation']
            for entry in json.loads(result.read_text())['validation']
        })
    atomic_save(out / 'best.json', state['champion'])
    started = time.monotonic()
    initial_generation = state['generation']
    with ExitStack() as stack:
        pool = stack.enter_context(concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs))
        validation_pool = pool
        if args.validation_realtime:
            validation_pool = stack.enter_context(
                concurrent.futures.ThreadPoolExecutor(max_workers=args.validation_jobs)
            )
        if initial is not None and initial != baseline and not progress.exists():
            try:
                games = results(validate(validation_pool, args, profile_path(profiles, initial),
                                         base_path, validation_seeds))
            except DeadlineReached:
                return
            points = score(games)
            state['elites'] = [initial]
            state['validated'] = [genome_id(initial)]
            state['games'] = len(games)
            if tally(games)[0] > len(games) / 2:
                state['champion'] = initial
                state['validation_score'] = points
            atomic_save(progress, state)
            atomic_save(out / 'best.json', state['champion'])
            if args.validation_realtime:
                atomic_save(out / 'initial-evaluation.json', summarize_games(games, 'main', 'main'))
            print(json.dumps({'initial_wld': tally(games), 'initial_score': points}), flush=True)
        while args.until is None or time.time() < args.until:
            if args.generations is not None and state['generation'] >= initial_generation + args.generations:
                break
            try:
                state, record = generation(pool, validation_pool, args, state, baseline, profiles,
                                           validation_seeds)
            except DeadlineReached:
                break
            atomic_save(history / f'{state["generation"]:06}.json', record)
            atomic_save(progress, state)
            atomic_save(out / 'best.json', state['champion'])
            print(json.dumps({key: record[key] for key in (
                'generation', 'promoted', 'validation_score', 'total_games',
            )} | {'elapsed_seconds': round(time.monotonic() - started, 1)}), flush=True)
    print(json.dumps({'status': 'finished', 'generation': state['generation'],
                      'total_games': state['games']}), flush=True)


def evaluate(args):
    args.output.mkdir(parents=True, exist_ok=False)
    seeds = random.Random(args.seed).sample(range(FINAL_START, 2 * FINAL_START), args.pairs)
    atomic_save(args.output / 'evaluation.json', {
        'seeds': seeds, 'seconds': args.seconds, 'realtime': args.realtime,
        'batches_per_move': None if args.realtime else args.batches_per_move,
        'batch_size': None if args.realtime else args.batch_size,
        'countdown': args.countdown if args.realtime else 0, 'jobs': args.jobs,
        'threads': args.threads, 'max_nodes': args.max_nodes,
        'sha256': {key: hashlib.sha256(getattr(args, key).read_bytes()).hexdigest()
                   for key in ('engine', 'rules', 'candidate', 'baseline')},
    })
    games = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = schedule(pool, args, args.candidate, args.baseline, seeds, args.batches_per_move,
                           args.output if args.replays else None, args.realtime)
        for future in concurrent.futures.as_completed(futures):
            games.append(future.result())
            summary = summarize_games(sorted(games, key=lambda game: game['game']), 'main', 'main')
            atomic_save(args.output / 'summary.json', summary)
    print(json.dumps({key: value for key, value in summary.items() if key != 'results'}), flush=True)


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be positive')
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='mode', required=True)
    learning = commands.add_parser('train', help='evolve or resume a population')
    comparison = commands.add_parser('evaluate', help='evaluate a frozen profile on separate seeds')
    for command in (learning, comparison):
        command.add_argument('--engine', type=Path, default=Path('target/release/hikari_rei'))
        command.add_argument('--rules', type=Path, default=Path('target/release/examples/arena_rules'))
        command.add_argument('--output', type=Path, required=True)
        command.add_argument('--seed', type=int, default=20261126)
        command.add_argument('--jobs', type=positive, default=max(1, (os.cpu_count() or 1) // 2))
        command.add_argument('--batches-per-move', type=positive, default=12)
        command.add_argument('--batch-size', type=positive, default=16)
        command.add_argument('--threads', type=positive, default=1)
        command.add_argument('--max-nodes', type=positive)
        command.add_argument('--countdown', type=float, default=3)
        command.add_argument('--seconds', type=positive, default=60)
        command.add_argument('--pairs', type=positive, default=3)
    learning.add_argument('--population', type=positive, default=12)
    learning.add_argument('--validation-pairs', type=positive, default=12)
    learning.add_argument('--validation-batches', type=positive, default=24)
    learning.add_argument('--validation-high-batches', type=positive,
                          help='use this budget for alternating validation seeds')
    learning.add_argument('--validation-realtime', action='store_true',
                          help='validate finalists with the normal continuous search')
    learning.add_argument('--realtime-fitness', action='store_true',
                          help='use continuous search also for the genetic tournament')
    learning.add_argument('--finalists', type=positive, default=2)
    learning.add_argument('--validation-jobs', type=positive, default=2)
    learning.add_argument('--validation-seconds', type=positive, default=90)
    learning.add_argument('--initial-weights', type=Path, help='seed a new run with this profile')
    learning.add_argument('--generations', type=positive)
    learning.add_argument('--until', type=deadline, help='ISO 8601 timestamp with a timezone offset')
    comparison.add_argument('--candidate', type=Path, required=True)
    comparison.add_argument('--baseline', type=Path, required=True)
    comparison.add_argument('--realtime', action='store_true')
    comparison.add_argument('--replays', action='store_true')
    args = parser.parse_args()
    if not math.isfinite(args.countdown) or args.countdown < 0:
        parser.error('--countdown must be finite and nonnegative')
    if args.mode == 'train':
        if args.population < 5:
            parser.error('--population must be at least 5')
        if args.generations is None and args.until is None:
            parser.error('train requires --generations or --until')
        if args.validation_realtime and args.validation_high_batches is not None:
            parser.error('--validation-high-batches and --validation-realtime are mutually exclusive')
        if args.realtime_fitness and not args.validation_realtime:
            parser.error('--realtime-fitness requires --validation-realtime')
        if args.finalists >= args.population:
            parser.error('--finalists must be less than --population')
    args.engine = args.engine.resolve()
    args.rules = args.rules.resolve()
    if args.mode == 'train':
        train(args)
    else:
        evaluate(args)


if __name__ == '__main__':
    main()
