#!/usr/bin/env python3
"""Real-time development arena: shared Hikari 24-row/SRS/attack/input rules.

Both TBP engines ponder continuously. Six public pieces, a 3s countdown and
normal game speed by default. Entry delay is 3 frames and line clear delay
is 38 frames. Garbage arrives after 60 frames, cancels FIFO and rises only
on a nonclear lock, at most 8 rows per lock.
This is development evaluation, not the reserved1000-seed evaluation.
"""
import argparse, collections, hashlib, json, pathlib, queue, random, subprocess, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from itertools import count
import math

KINDS = list('IOTLJSZ')
RULE_FPS = 60
SUGGESTION_TIMEOUT = 3

def save(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n')
    temporary.replace(path)

class Engine:
    def __init__(self, command, log):
        self.files = ExitStack()
        try:
            self.log = self.files.enter_context(open(log, 'w')) if log else None
            err = self.files.enter_context(open(str(log)+'.stderr', 'w')) if log else None
            self.p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True, bufsize=1)
        except BaseException:
            self.files.close()
            raise
        self.messages = queue.Queue(); self.closed = False
        def read():
            for line in self.p.stdout:
                try: self.messages.put(json.loads(line))
                except Exception as e: self.messages.put({'type':'transport_error','error':str(e)})
            self.messages.put({'type':'transport_error','error':'engine stdout closed'})
        threading.Thread(target=read, daemon=True).start()
        try:
            self.info = self.get(); assert self.info['type']=='info', self.info
            self.send({'type':'rules','randomizer':'seven_bag'}); assert self.get()['type']=='ready'
        except BaseException:
            self.close()
            raise
    def record(self, direction, msg):
        if self.log:
            self.log.write(json.dumps({'time': time.monotonic(), direction: msg})+'\n')
            self.log.flush()
    def send(self, msg):
        self.record('in', msg)
        self.p.stdin.write(json.dumps(msg)+'\n'); self.p.stdin.flush()
    def receive(self, timeout):
        try: msg=self.messages.get(timeout=timeout)
        except queue.Empty: return None
        self.record('out', msg)
        if msg.get('type')=='transport_error' or msg.get('type')=='error': raise RuntimeError(msg)
        return msg
    def poll(self):
        return self.receive(0)
    def get(self):
        msg = self.receive(15)
        if msg is None:
            raise RuntimeError('engine response timed out')
        return msg
    def close(self):
        if self.closed:return
        self.closed=True
        try:self.send({'type':'quit'});self.p.wait(timeout=3)
        except Exception:self.p.kill();self.p.wait()
        self.p.stdin.close()
        self.p.stdout.close()
        self.files.close()

class Rules:
    def __init__(self, exe):
        self.p=subprocess.Popen([str(exe)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,bufsize=1)
    def call(self, board, pieces, move=None):
        self.p.stdin.write(json.dumps({'op':'plan' if move else 'legal','board':board,'queue':pieces,'move':move})+'\n');self.p.stdin.flush()
        v=json.loads(self.p.stdout.readline())
        if 'error' in v:raise RuntimeError(v['error'])
        return v
    def close(self):
        self.p.terminate()
        self.p.wait()
        self.p.stdin.close()
        self.p.stdout.close()

class Bag:
    def __init__(self, seed):self.rng=random.Random(seed);self.remaining=[]
    def draw(self):
        if not self.remaining:self.remaining=KINDS.copy();self.rng.shuffle(self.remaining)
        return self.remaining.pop()

def cancel(pending, amount):
    while amount and pending:
        take=min(amount,pending[0]['rows']);pending[0]['rows']-=take;amount-=take
        if not pending[0]['rows']:pending.popleft()
    return amount

def rise(board, pending, frame):
    raised=0;death=False
    while pending and pending[0]['due']<=frame and raised<8:
        item=pending[0];n=min(item['rows'],8-raised)
        death |= any(board['rows'][-n:])
        board['rows']=[1023 ^ (1<<item['hole'])]*n+board['rows'][:-n]
        item['rows']-=n;raised+=n
        if not item['rows']:pending.popleft()
    return raised, bool(death)

def start_message(player):
    b=player['board']
    cells=[[('G' if mask&(1<<x) else None) for x in range(10)] for mask in b['rows']]+[[None]*10 for _ in range(16)]
    return {'type':'start','board':cells,'queue':player['queue'],'hold':b['hold'],'combo':b['ren'],
            'back_to_back':b['back_to_back'],'randomizer':{'type':'seven_bag','bag_state':player['bag'].remaining.copy()}}

def player(name, seed):
    bag=Bag(seed)
    return {'name':name,'bag':bag,'queue':[bag.draw() for _ in range(6)],'board':{'rows':[0]*24,'hold':None,'bag':0,'ren':0,'back_to_back':False},
            'pending':collections.deque(),'ready':0,'request':None,'suggestion_since':None,'active':None,'pieces':0,'lines':0,'attack':0,'sent':0,'received':0,'dead':False}


def request_suggestion(player, engine, frame):
    if player['suggestion_since'] is None:
        player['suggestion_since'] = time.monotonic()
    engine.send({'type': 'suggest'})
    player['request'] = frame

TIME_LIMIT_TIEBREAK = (('attack', 'apm'), ('sent', 'sent_apm'))

def decide_winner(players, time_limit_tiebreak):
    left, right = players
    if left['dead'] != right['dead']:
        return (right if left['dead'] else left)['name'], None
    if time_limit_tiebreak and not left['dead']:
        # Both players share the same match duration, so compare exact totals.
        for total, metric in TIME_LIMIT_TIEBREAK:
            if left[total] != right[total]:
                return (left if left[total] > right[total] else right)['name'], metric
    return None, None

def engine_resigned(message, player):
    if not message.get('move_info', {}).get('search', {}).get('dead', False):
        return False
    board = message.get('board', {})
    return message.get('queue') == player['queue'] and all(
        board.get(key) == player['board'][key]
        for key in ('rows', 'hold', 'ren', 'back_to_back')
    )

def search_summary(samples):
    summary = {'suggestions': len(samples)}
    for index, name in enumerate(('generated', 'expanded', 'live_nodes')):
        values = sorted(sample[index] for sample in samples)
        if values:
            summary[name] = {
                'median': values[(len(values) - 1) // 2],
                'p90': values[(len(values) - 1) * 9 // 10],
                'max': values[-1],
                'at_least_1m': sum(value >= 1_000_000 for value in values),
                'at_least_10m': sum(value >= 10_000_000 for value in values),
            }
    return summary


def game(args, number, seed, order, commands, rules, out, *, virtual=False,
         check_deadline=None, measure_search=False):
    engines=[];players=[player(name,seed) for name in order];events=[];reason='time_limit';max_lag=0;lag_sum=0;frames=0
    samples = [[], []]
    previous = [(0, 0), (0, 0)]
    speed = getattr(args, 'speed', 1)
    game_frames = count() if args.seconds is None else range(args.seconds * RULE_FPS)
    try:
        for side,p in enumerate(players):
            cmd=commands[p['name']]
            eng=Engine(cmd,out/f'game-{number}-side-{side}.jsonl' if out else None);engines.append(eng);eng.send(start_message(p))
        time.sleep(args.countdown / speed)
        base=time.monotonic();holes=[random.Random(seed^0xAAA),random.Random(seed^0xBBB)]
        for frame in game_frames:
            if check_deadline is not None and frame % RULE_FPS == 0:
                check_deadline()
            if not virtual:
                target=base+frame/RULE_FPS/speed;now=time.monotonic()
                if now<target:time.sleep(target-now)
                lag=max(0,time.monotonic()-target);max_lag=max(max_lag,lag);lag_sum+=lag
            frames=frame+1
            outgoing=[0,0]
            for side,(p,eng) in enumerate(zip(players,engines)):
                if p['active'] and p['active']['lock_frame']<=frame:
                    plan=p.pop('active');p['active']=None
                    p['board']=plan['board'];p['pieces']+=1;p['lines']+=plan['lines'];p['attack']+=plan['attack'];p['dead']|=plan['death']
                    eng.send({'type':'play','move':plan['move']})
                    for _ in range(plan['consumed']):
                        p['queue'].pop(0);piece=p['bag'].draw();p['queue'].append(piece);eng.send({'type':'new_piece','piece':piece})
                    outgoing[side]=cancel(p['pending'],plan['attack']);p['sent']+=outgoing[side]
                    raised=0
                    if not plan['lines']:
                        raised,death=rise(p['board'],p['pending'],frame);p['received']+=raised;p['dead']|=death
                    p['ready']=frame+3+(38 if plan['lines'] else 0)
                    if out:
                        events.append({'frame':frame,'side':side,'move':plan['move'],'path':plan['path'],'board':p['board'].copy(),'queue':p['queue'].copy(),
                                       'attack':plan['attack'],'sent':outgoing[side],'received':raised,'lines':plan['lines'],'pieces':p['pieces']})
                    if raised:
                        eng.send({'type':'stop'});eng.send(start_message(p))
                        previous[side] = (0, 0)
                if virtual and not p['dead'] and p['active'] is None and frame>=p['ready']:
                    request_suggestion(p, eng, frame)
                msg=(eng.get() if p['request'] is not None else None) if virtual else eng.poll()
                if msg is not None:
                    if msg['type']!='suggestion' or p['request'] is None:raise RuntimeError(f'unexpected message {msg}')
                    p['request']=None;moves=msg.get('moves',[])
                    if measure_search and moves:
                        stats = msg['move_info']['search']
                        generated, expanded = previous[side]
                        samples[side].append((stats['generated'] - generated,
                                              stats['expanded'] - expanded, stats['nodes']))
                        previous[side] = (stats['generated'], stats['expanded'])
                    if not moves:
                        p['dead']=not rules.call(p['board'],p['queue'])['legal']
                        if not p['dead']:
                            if engine_resigned(msg, p):
                                p['dead'] = True
                                reason = 'resign'
                            # Cold Clear can answer before its freshly started root has children.
                            elif p['name'] != 'cold-clear-2':
                                raise RuntimeError(f'{p["name"]}: empty suggestion despite reachable placements')
                    else:
                        p['suggestion_since'] = None
                        mv=moves[0]
                        try:
                            plan=rules.call(p['board'],p['queue'],mv)
                        except RuntimeError as error:
                            raise RuntimeError(f'{p["name"]}: {error}; move {mv}') from error
                        plan.update(move=mv,lock_frame=frame+plan['frames']);p['active']=plan
                if not virtual and not p['dead'] and p['active'] is None and p['request'] is None and frame>=p['ready']:
                    if not rules.call(p['board'],p['queue'])['legal']:p['dead']=True
                    else:request_suggestion(p, eng, frame)
                since = p['suggestion_since']
                if not p['dead'] and since is not None and time.monotonic()-since>SUGGESTION_TIMEOUT:
                    raise RuntimeError(f'{p["name"]}: no playable suggestion within 3s')
            for side,amount in enumerate(outgoing):
                if amount:players[1-side]['pending'].append({'rows':amount,'due':frame+60,'hole':holes[side].randrange(10)})
            if any(p['dead'] for p in players):
                if reason == 'time_limit':
                    reason = 'top_out'
                break
        winner, tiebreak = decide_winner(players, reason == 'time_limit' and args.main is not None)
        seconds = frames / RULE_FPS
        wall_seconds = time.monotonic() - base
        player_stats = []
        for side, p in enumerate(players):
            stats = {k: p[k] for k in ['name', 'pieces', 'lines', 'attack', 'sent', 'received', 'dead', 'board']}
            stats['apm'] = p['attack'] * 60 / seconds
            stats['sent_apm'] = p['sent'] * 60 / seconds
            stats['pps'] = p['pieces'] / seconds
            if measure_search:
                stats['search_per_suggestion'] = search_summary(samples[side])
            player_stats.append(stats)
        result={'game':number,'seed':seed,'order':order,'winner':winner,'reason':reason,'tiebreak':tiebreak,'seconds':seconds,
                'wall_seconds':wall_seconds,
                'max_host_lag_seconds':max_lag,'mean_host_lag_seconds':lag_sum/frames,'players':player_stats,
                'events':events,'engine_info':[e.info for e in engines]}
        if out:
            save(out/f'game-{number}.json',result)
        return result
    finally:
        for eng in engines:eng.close()

def summarize_games(results, opponent_key, opponent_name):
    hikari_wins = sum(game['winner'] == 'hikari' for game in results)
    return {
        'games': len(results),
        'hikari_wins': hikari_wins,
        f'{opponent_key}_wins': sum(game['winner'] == opponent_name for game in results),
        'draws': sum(game['winner'] is None for game in results),
        'hikari_win_rate': hikari_wins / len(results),
        'results': results,
    }


def run_matches(args, commands, rules_path, out, opponent_key, opponent_name):
    stopping = threading.Event()
    results = []

    def check_stop():
        if stopping.is_set():
            raise InterruptedError('match run stopped')

    def play(number):
        check_stop()
        seed = args.seed + number // 2
        order = [opponent_name, 'hikari'] if number % 2 else ['hikari', opponent_name]
        rules = Rules(rules_path)
        try:
            result = game(args, number, seed, order, commands, rules, out,
                          virtual=args.batches_per_move is not None, check_deadline=check_stop,
                          measure_search=args.measure_search)
            result.pop('events')
            return result
        finally:
            rules.close()

    pool = ThreadPoolExecutor(max_workers=min(args.games, args.jobs))
    try:
        futures = {pool.submit(play, number): number for number in range(args.games)}
        for future in as_completed(futures):
            number = futures[future]
            try:
                result = future.result()
            except Exception as error:
                save(out / 'error.json', {'error': str(error), 'completed_games': len(results),
                                          'game': number, 'seed': args.seed + number // 2})
                raise
            results.append(result)
            completed = sorted(results, key=lambda record: record['game'])
            save(out / 'summary.json', summarize_games(completed, opponent_key, opponent_name))
            print(json.dumps(result, ensure_ascii=False), flush=True)
    finally:
        stopping.set()
        pool.shutdown(wait=True, cancel_futures=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--hikari', type=pathlib.Path, required=True)
    opponent = ap.add_mutually_exclusive_group(required=True)
    opponent.add_argument('--cold-clear', type=pathlib.Path, help='Cold Clear executable')
    opponent.add_argument('--main', type=pathlib.Path, help='Baseline Hikari executable')
    ap.add_argument('--rules', type=pathlib.Path, required=True)
    ap.add_argument('--threads', type=int, default=1, help='Search workers per Hikari engine')
    ap.add_argument('--max-nodes', type=int, help='Resident search node limit per Hikari engine')
    ap.add_argument('--measure-search', action='store_true', help='Record generated, expanded and live nodes per suggestion')
    ap.add_argument('--hikari-weights', type=pathlib.Path)
    ap.add_argument('--main-weights', type=pathlib.Path, help='Weight profile for --main')
    ap.add_argument('--batches-per-move', type=int, help='Use virtual time and this many search batches per suggestion with --main')
    ap.add_argument('--batch-size', type=int, default=16, help='Leaf selections per synchronous batch')
    ap.add_argument('--output', type=pathlib.Path, required=True)
    ap.add_argument('--games', type=int, default=4)
    ap.add_argument('--jobs', type=int, default=6, help='Maximum simultaneous matches (default: 6)')
    ap.add_argument('--speed', type=float, default=1, help='Game speed multiplier (default: 1)')
    ap.add_argument('--seconds', type=int, help='Game time limit in seconds (default: unlimited)')
    ap.add_argument('--countdown', type=float, default=3, help='Warm-up in game seconds')
    ap.add_argument('--seed', type=int, default=1611001)
    args = ap.parse_args()
    counts = (args.games, args.threads, args.jobs, args.seconds, args.max_nodes)
    if any(value is not None and value < 1 for value in counts):
        ap.error('games, seconds, threads, jobs and node limit must be positive')
    if not math.isfinite(args.speed) or args.speed <= 0:
        ap.error('--speed must be finite and positive')
    if not math.isfinite(args.countdown) or args.countdown < 0:
        ap.error('countdown must be finite and nonnegative')
    if args.main is None and (args.main_weights is not None or args.batches_per_move is not None):
        ap.error('--main-weights and --batches-per-move require --main')
    if args.main is None and args.measure_search:
        ap.error('--measure-search requires two Hikari engines (--main)')
    if args.batches_per_move is not None and (args.batches_per_move < 1 or args.batch_size < 1):
        ap.error('batch count and size must be positive')
    if args.batches_per_move is not None and args.speed != 1:
        ap.error('--speed cannot be used with --batches-per-move')

    hikari = args.hikari.resolve()
    rules_path = args.rules.resolve()
    tbp_args = ['tbp', '--threads', str(args.threads)]
    if args.max_nodes is not None:
        tbp_args += ['--max-nodes', str(args.max_nodes)]
    if args.batches_per_move is not None:
        tbp_args += ['--batches-per-move', str(args.batches_per_move), '--batch-size', str(args.batch_size)]
        args.countdown = 0
    if args.main is not None:
        opponent_name = opponent_key = 'main'
        opponent_path = args.main.resolve()
        opponent_command = [str(opponent_path), *tbp_args]
    else:
        opponent_name, opponent_key = 'cold-clear-2', 'cold_clear'
        opponent_path = args.cold_clear.resolve()
        opponent_command = [str(opponent_path)]
    commands = {'hikari': [str(hikari), *tbp_args], opponent_name: opponent_command}
    binaries = {'hikari': hikari, opponent_key: opponent_path, 'rules': rules_path}
    weights = {}
    for name, path in [('hikari', args.hikari_weights), ('main', args.main_weights)]:
        if path is not None:
            path = path.resolve()
            commands[name] += ['--weights', str(path)]
            weights[name] = {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}

    out = args.output
    out.mkdir(parents=True, exist_ok=False)
    manifest = {
        'rules': __doc__,
        'seconds': args.seconds,
        'speed': args.speed if args.batches_per_move is None else None,
        'countdown': args.countdown,
        'seed': args.seed,
        'games': args.games,
        'jobs': args.jobs,
        'workers_each': args.threads,
        'hikari_max_nodes': args.max_nodes,
        'batches_per_move': args.batches_per_move,
        'batch_size': args.batch_size if args.batches_per_move else None,
        'weights': weights,
        'time_limit_tiebreak': [metric for _, metric in TIME_LIMIT_TIEBREAK]
                              if args.main is not None and args.seconds is not None else [],
        'binaries': {
            name: {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
            for name, path in binaries.items()
        },
    }
    save(out / 'manifest.json', manifest)
    run_matches(args, commands, rules_path, out, opponent_key, opponent_name)

if __name__=='__main__':main()
