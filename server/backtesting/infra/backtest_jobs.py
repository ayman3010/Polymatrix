"""Local persisted jobs; two bounded subprocess workers, no arbitrary strategy imports."""
from .provenance import source_hashes
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import uuid
from dataclasses import asdict
from datetime import date, datetime, timezone

from server.backtesting.infra.strategy_catalog import STRATEGIES, normalize_parameters
from server.backtesting.infra.data import PMDataReader, market_from_slug, recorder_root, write_json
from server.backtesting.infra.policy import fingerprint
from server.backtesting.infra.strategy_graph import ROOT, REPLAYS, access_policy, execution_settings, feed_market
from server.backtesting.infra.replay_chart import replay_inputs
from server.backtesting.infra.execution_settings import from_config
from server.backtesting.infra.binance import BinanceFeed, default_root


class BacktestingService:
    def __init__(self, root=ROOT, *, start_worker=True, recover=True):
        self.root=Path(root);self.data=self.root/'server/backtesting/data/pmdata'
        self.jobs=self.root/'server/backtesting/results/web_jobs';self.jobs.mkdir(parents=True,exist_ok=True)
        self.lock=threading.RLock();self.queue=queue.Queue(maxsize=8);self.processes={}
        # The command-line saver shares this store with the app; it must not touch the app's live jobs.
        for path in (self.jobs.glob('*/job.json') if recover else ()):
            job=json.loads(path.read_text())
            if job['status'] in {'queued','running'}:
                job.update(status='interrupted',error='Server restarted before this run completed.')
                self._save(job)
        if start_worker:
            for index in range(2):
                threading.Thread(target=self._worker,daemon=True,name=f'backtesting-worker-{index}').start()

    def _save(self, job):
        path=self.jobs/job['id'];path.mkdir(exist_ok=True)
        write_json(path/'job.tmp',job);os.replace(path/'job.tmp',path/'job.json')

    def get(self, identifier):
        if not isinstance(identifier,str) or len(identifier)!=32 or any(c not in '0123456789abcdef' for c in identifier):raise ValueError('Invalid run ID')
        path=self.jobs/identifier/'job.json'
        if not path.exists():raise FileNotFoundError('Run not found')
        job=json.loads(path.read_text())
        progress=self.jobs/identifier/'result/progress.json'
        if job.get('kind')=='batch' and progress.exists():
            job['progress']=json.loads(progress.read_text())
        return job

    def markets(self, query, strategy=None):
        if strategy is not None and strategy not in {s['id'] for s in STRATEGIES}:
            raise ValueError('Unknown strategy')
        query=str(query).lower().strip()
        out=[];seen=set()
        # Directory names are inspected; denied market files are never opened. The recorder fallback fills the
        # markets that PMData lacks.
        for asset,frame in [('btc','5m'),('eth','5m'),('sol','5m'),('btc','15m')]:
            days={}
            for base in (self.data,recorder_root(self.data)):
                directory=base/'polymarket/l2'/asset/frame
                if directory.exists():
                    for day in directory.iterdir():days.setdefault(day.name,[]).append(day)
            for name in sorted(days,reverse=True):
                if name < STRATEGIES[0]['earliest']:
                    continue
                try:
                    date.fromisoformat(name)
                except ValueError:
                    continue
                files=sorted({p.stem:p for day in reversed(days[name]) if day.is_dir() for p in day.glob('*.parquet')}.values(),key=lambda p:p.stem)
                for p in files:
                    if p.stem in seen:continue
                    seen.add(p.stem)
                    if query and query not in p.stem and query not in name:continue
                    try:m=market_from_slug(p.stem);access_policy(m,strategy)
                    except (ValueError,PermissionError):continue
                    out.append({'slug':m.slug,'label':f'{asset.upper()} {frame} · {datetime.fromtimestamp(m.start_us/1e6,timezone.utc):%Y-%m-%d %H:%M} UTC'})
                    if len(out)>=50:return out
        return out

    def submit(self,strategy,slug,policy,parameters=None,execution=None):
        parameters=normalize_parameters(strategy,parameters)
        if any(s['id']==strategy and s.get('chart_supported') is False for s in STRATEGIES):
            raise ValueError('This strategy is available in Simulate only')
        if strategy not in {s['id'] for s in STRATEGIES}:raise ValueError('Unknown strategy')
        cfg=execution_settings(strategy, policy, execution=execution)
        settings=from_config(cfg)
        m=market_from_slug(slug);guard=access_policy(m,strategy)
        if strategy in REPLAYS:     # a maker replay's chart (replay_chart.py) also reads the prints and earlier Binance
            reader,feed=replay_inputs(m,guard,self.data)
        else:
            reader=PMDataReader(self.data,[m],guard)
            if reader.market_file(m,'l2') is None:
                raise FileNotFoundError('No local L2 data for this market')
            reader.record_reference_prices()
            feed=BinanceFeed(default_root(),(m.asset,),guard.start_us,guard.end_us,
                             market=feed_market(strategy,parameters))
            feed.record_files()
        strategy_inputs={}
        spec={'parameters':parameters,'strategy':strategy,'market':slug,'book_policy':policy,'config':asdict(cfg),
              'execution':settings,
              'data':{**reader.sources,**feed.sources},'missing':reader.missing+feed.missing,'strategy_inputs':strategy_inputs,
              'engine':source_hashes(self.root)}
        return self._enqueue(spec,parameters=parameters,strategy=strategy,market=slug,book_policy=policy,
                             execution=settings)

    def submit_batch(self,strategy,start,end,series,parameters=None,book_policy='book_first',decision_mode=None,
                     execution=None):
        from .batch import specification,reader_sources
        parameters,markets,guard,config,decision_mode=specification(
            strategy,start,end,series,parameters,book_policy,decision_mode,execution)
        settings=from_config(config)
        strategy_inputs={}
        reader=PMDataReader(self.data,markets,guard,include_trades=False,include_prices=True)
        reader_sources(reader,strategy)
        feed=BinanceFeed(default_root(),tuple(sorted({m.asset for m in markets})),guard.start_us,guard.end_us,
                       market=feed_market(strategy,parameters))
        feed.record_files()
        spec={'kind':'batch','strategy':strategy,'start':start,'end':end,'series':series,'parameters':parameters,
              'config':asdict(config),'execution':settings,'data':{**reader.sources,**feed.sources},'missing':sorted(set(reader.missing)|set(feed.missing)), 'strategy_inputs':strategy_inputs,
              'engine':source_hashes(self.root)}
        fields=dict(kind='batch',parameters=parameters,strategy=strategy,start=start,end=end,
                    series=series,book_policy=book_policy,execution=settings)
        return self._enqueue(spec,**fields)

    def _enqueue(self,spec,**fields):
        key=fingerprint(spec)
        with self.lock:
            for p in self.jobs.glob('*/job.json'):
                job=json.loads(p.read_text())
                if job['key']==key and job['status'] in {'queued','running','completed'}:
                    if job['status'] != 'completed' or (self.jobs/job['id']/'result/web_result.json').exists():return job
            if self.queue.full():raise RuntimeError('Backtesting queue is full; retry after a run finishes.')
            job={'id':uuid.uuid4().hex,'key':key,'status':'queued','spec':spec,**fields}
            self._save(job);self.queue.put_nowait(job['id']);return job

    def cancel(self, identifier):
        with self.lock:
            job=self.get(identifier)
            if job['status'] not in {'queued','running'}:
                raise ValueError('Run is not running')
            job.update(status='cancelled',error='Stopped by user.')
            self._save(job)
            proc=self.processes.get(identifier)
        if proc is not None:
            self._stop_process(proc)
        return job

    def _stop_process(self, proc):
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
            proc.wait(timeout=5)

    def _worker(self):
        while True:
            identifier=self.queue.get()
            try:self._execute(identifier)
            finally:self.queue.task_done()

    def _execute(self, identifier):
        folder=self.jobs/identifier
        with self.lock:
            job=self.get(identifier)
            if job['status']!='queued':
                return
            job['status']='running';self._save(job)
        try:
            if job.get('kind')=='batch':
                command=[sys.executable,'-m','server.backtesting.infra.batch','--start',job['start'],'--end',job['end'],'--series',job['series']]
            else:
                command=[sys.executable,'-m','server.backtesting.infra.strategy_graph','--market',job['market'],'--no-plot']
            command += ['--strategy',job['strategy'],'--parameters',json.dumps(job.get('parameters',{})),
                        '--book-policy',job['book_policy'],'--output',str(folder/'result')]
            if job.get('execution') is not None:
                command += ['--execution',json.dumps(job['execution'])]
            timeout=int(os.environ.get('BACKTEST_BATCH_TIMEOUT_S','7200')) if job.get('kind')=='batch' else 600
            with (folder/'worker.log').open('w') as log:
                proc=subprocess.Popen(command,cwd=self.root,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
                with self.lock:
                    current=self.get(identifier)
                    if current['status']=='cancelled':
                        self._stop_process(proc)
                        return
                    self.processes[identifier]=proc
                try:
                    returncode=proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self._stop_process(proc)
                    raise
                finally:
                    with self.lock:
                        self.processes.pop(identifier, None)
            with self.lock:
                job=self.get(identifier)
                if job['status']=='cancelled':
                    return
            if returncode:
                raise subprocess.CalledProcessError(returncode, command)
            manifest=json.loads((folder/'result/manifest.json').read_text())
            if manifest['source_hashes']!=job['spec']['data'] or manifest['infra_hashes']!=job['spec']['engine'] or manifest['config']!=job['spec']['config']:
                raise RuntimeError('Inputs changed while running; submit a new run.')
            if manifest.get('strategy_inputs',{}) != job['spec'].get('strategy_inputs',{}):
                raise RuntimeError('Strategy models or research inputs changed while running; submit a new run.')
            # A restart of the app during a command-line run marks the job interrupted; the run went on.
            job['status']='completed';job.pop('error',None)
        except Exception as error:
            with self.lock:
                job=self.get(identifier)
                if job['status']=='cancelled':
                    return
            message=str(error)
            if isinstance(error, subprocess.CalledProcessError):
                log_path=folder/'worker.log'
                tail=log_path.read_text(errors='replace')[-8000:] if log_path.exists() else ''
                if 'OutOfMemoryException' in tail:
                    message='Data loading exceeded the database memory allowance. See worker.log for details.'
                else:
                    lines=[line.strip() for line in tail.splitlines() if line.strip()]
                    message=f"Simulation failed: {lines[-1][:600]}" if lines else 'Simulation worker exited unexpectedly; see worker.log.'
            job.update(status='failed',error=message)
        self._save(job)

    def result(self,identifier):
        job=self.get(identifier)
        if job['status']!='completed':raise ValueError('Run has not completed')
        payload = json.loads((self.jobs/identifier/'result/web_result.json').read_text())
        replay = payload.get('replay')
        if isinstance(replay, dict) and ('binance' not in replay or 'coinbase' not in replay):
            try:
                from server.backtesting.infra.web_result import attach_venue_spot
            except ImportError:
                from backtesting.infra.web_result import attach_venue_spot
            attach_venue_spot(replay)
        return payload
