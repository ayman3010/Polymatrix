"""Backtesting catalogue and asynchronous local runs."""
from flask import Blueprint, jsonify, request, send_file
import threading
from server.backtesting.infra.strategy_catalog import catalogue
from server.backtesting.infra.execution_settings import FIELDS as EXECUTION_FIELDS
from server.backtesting.infra.backtest_jobs import BacktestingService

backtesting_bp=Blueprint('backtesting',__name__,url_prefix='/api/backtesting')
_service=None
_lock=threading.Lock()
def service():
    global _service
    with _lock:
        if _service is None:_service=BacktestingService()
    return _service

@backtesting_bp.errorhandler(Exception)
def error(exc):
    code=403 if isinstance(exc,PermissionError) else 404 if isinstance(exc,FileNotFoundError) else 400 if isinstance(exc,(ValueError,TypeError)) else 503
    return jsonify(error=str(exc)),code

@backtesting_bp.get('/strategies')
def strategies():return jsonify(strategies=catalogue(),execution_fields=EXECUTION_FIELDS)

@backtesting_bp.get('/markets')
def markets():return jsonify(markets=service().markets(request.args.get('q',''),request.args.get('strategy')))

@backtesting_bp.post('/runs')
def submit():
    body=request.get_json()
    if not isinstance(body,dict) or set(body)-{'strategy','market','book_policy','parameters','execution'}:raise ValueError('Expected strategy, market and book_policy')
    if not all(isinstance(body.get(k),str) for k in ['strategy','market']):raise ValueError('Strategy and market are required')
    job=service().submit(body['strategy'],body['market'],body.get('book_policy','book_first'),body.get('parameters'),body.get('execution'))
    return jsonify({k:v for k,v in job.items() if k!='spec'}),202

@backtesting_bp.get('/runs/<identifier>')
def status(identifier):return jsonify({k:v for k,v in service().get(identifier).items() if k!='spec'})

@backtesting_bp.get('/runs/<identifier>/result')
def result(identifier):return jsonify(service().result(identifier))

@backtesting_bp.post('/runs/<identifier>/cancel')
def cancel(identifier):
    return jsonify({k:v for k,v in service().cancel(identifier).items() if k!='spec'})


@backtesting_bp.post('/simulations')
def simulate():
    body=request.get_json()
    allowed={'strategy','start','end','series','parameters','book_policy','decision_mode','execution'}
    if not isinstance(body,dict) or set(body)-allowed:
        raise ValueError('Expected strategy, UTC start/end, market series and optional parameters, policy, or decision mode')
    if not all(isinstance(body.get(k),str) for k in ('strategy','start','end','series')):
        raise ValueError('Strategy, UTC start/end and market series are required')
    job=service().submit_batch(**body)
    return jsonify({k:v for k,v in job.items() if k!='spec'}),202


@backtesting_bp.get('/runs/<identifier>/artifacts/<name>')
def artifact(identifier,name):
    paths={'results.json':'web_result.json','manifest.json':'manifest.json','ledger.jsonl.gz':'simulation/ledger.jsonl.gz'}
    if name not in paths:raise ValueError('Unknown artifact')
    job=service().get(identifier)
    if job['status']!='completed':raise ValueError('Run has not completed')
    return send_file(service().jobs/identifier/'result'/paths[name],as_attachment=True,download_name=name)
