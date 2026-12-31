import { useEffect, useMemo, useRef, useState, type MouseEvent } from 'react';
import { AnimatePresence, motion, useReducedMotion } from 'framer-motion';
import { useQuery } from '@tanstack/react-query';
import { useLocation } from 'wouter';
import { ChevronLeft, ChevronRight, ChevronsLeft, ChevronsRight } from 'lucide-react';
import { backtestingApi as api, executionDefaults, executionErrors, executionPayload, executionValues, isActiveStatus, parameterErrors, parameterPayload, parameterValues, type ExecutionSettings, type SimulationJob } from '@/lib/backtestingApi';
import ExecutionSettingsFields from '@/components/ExecutionSettingsFields';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import StrategyParameterFields, { FieldLabel, SELECT_CLASS as selectClass } from '@/components/StrategyParameterFields';
import { useCachedSearch } from '@/hooks/useCachedSearch';
import { useStrategies } from '@/hooks/useStrategies';
import { cn } from '@/lib/classNames';
import { AnimatedBadge, type AnimatedBadgeStatus } from '@/components/beui/animated-badge';
import { AnimatedNumber } from '@/components/beui/animated-number';
import { Collapsible, CollapsibleContent, CollapsibleIndicator, CollapsibleTrigger } from '@/components/beui/collapsible';
import { EASE_OUT, SPRING_LAYOUT, SPRING_PANEL } from '@/components/beui/ease';

type Job = SimulationJob;
type Market={market:string;start_us:number;status:string;winner:string|null;outcome:string|null;filled_shares:string;average_entry_price:string|null;fees:string;pnl_lower:string;pnl_upper:string;cumulative_pnl:string;mismatch_affected:boolean;fills:unknown[];orders:unknown[];signal:unknown;decision?:unknown};
type Result={summary:Record<string,unknown>;markets:Market[];daily:{date:string;pnl:string}[];coverage:Record<string,number>;missing_files:string[];notes:string[];configuration:Record<string,unknown>};
const number=(v:unknown)=>v==null?'—':Number(v).toLocaleString(undefined,{maximumFractionDigits:4});
const money=(v:unknown)=>v==null?'—':`$${Number(v).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:4})}`;
const percent=(v:unknown)=>v==null?'—':`${(Number(v)*100).toFixed(2)}%`;
function tone(value:unknown) {
  const parsed=Number(value);
  if (!Number.isFinite(parsed) || parsed===0) return '';
  return parsed>0 ? 'text-emerald-500' : 'text-rose-500';
}
function finite(value:unknown) {
  const parsed=Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}
const FILTERS:[string,string][]=[
  ['all','All'],
  ['filled','Filled'],
  ['unfilled_attempt','Unfilled'],
  ['no_signal','No signal'],
  ['missing_data','Missing'],
];
function badgeStatus(status:string): AnimatedBadgeStatus {
  if (status==='filled' || status==='completed') return 'success';
  if (status==='unfilled_attempt') return 'warning';
  if (status==='missing_data' || status==='failed' || status==='cancelled' || status==='canceled') return 'danger';
  if (status==='running' || status==='queued') return 'loading';
  return 'neutral';
}
function statusText(status:string) {
  return status.replaceAll('_',' ');
}
function FilterPills({value,onChange}:{value:string;onChange:(next:string)=>void}) {
  return <div className="flex flex-wrap gap-1 rounded-full bg-muted/60 p-1" role="tablist" aria-label="Filter market results">
    {FILTERS.map(([id,label]) => <button key={id} type="button" role="tab" aria-selected={value===id} className={cn('relative rounded-full px-3 py-1 text-xs', value===id?'text-foreground':'text-muted-foreground')} onClick={()=>onChange(id)}>
      {value===id && <motion.span layoutId="simulation-filter" className="absolute inset-0 rounded-full bg-background shadow-sm" transition={SPRING_LAYOUT} />}
      <span className="relative">{label}</span>
    </button>)}
  </div>;
}
function KpiCard({label,value,format,rowTone,delay}:{label:string;value:number|null;format:(n:number)=>string;rowTone:string;delay:number}) {
  return <motion.div className="rounded-2xl border border-border bg-card p-4" initial={{opacity:0,y:10}} animate={{opacity:1,y:0}} transition={{delay,duration:0.35,ease:EASE_OUT}}>
    <div className="text-[11px] text-muted-foreground">{label}</div>
    <div className={cn('mt-1 font-mono text-2xl', rowTone)}>{value==null ? '—' : <AnimatedNumber value={value} startOnView={false} duration={0.9} format={format} />}</div>
  </motion.div>;
}
const ROWS_PER_PAGE=50;
type SortField='start'|'market'|'status'|'outcome'|'shares'|'entry'|'fees'|'pnl';
const NUMERIC_SORT=new Set<SortField>(['shares','entry','fees','pnl']);
const MARKET_COLUMNS:{label:string;field:SortField|null}[]=[
  {label:'Time',field:'start'},
  {label:'Market / details',field:'market'},
  {label:'Status',field:'status'},
  {label:'Bought / winner',field:'outcome'},
  {label:'Shares',field:'shares'},
  {label:'Entry price',field:'entry'},
  {label:'Fees',field:'fees'},
  {label:'Net P&L',field:'pnl'},
  {label:'Chart',field:null},
];
function numericValue(value:unknown) {
  if (value==null || value==='') return null;
  const parsed=Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}
function sortValue(market:Market, field:SortField): string | number | null {
  if (field==='start') return market.start_us;
  if (field==='market') return market.market;
  if (field==='status') return market.status;
  if (field==='outcome') return `${market.outcome ?? ''}\0${market.winner ?? ''}`;
  if (field==='shares') return numericValue(market.filled_shares);
  if (field==='entry') return numericValue(market.average_entry_price);
  if (field==='fees') return numericValue(market.fees);
  return numericValue(market.pnl_lower);
}
function compareMarkets(a:Market, b:Market, field:SortField, direction:'asc'|'desc') {
  const left=sortValue(a, field);
  const right=sortValue(b, field);
  let cmp=0;
  if (typeof left==='string' && typeof right==='string') cmp=left.localeCompare(right);
  else {
    const leftNumber=typeof left==='number' ? left : null;
    const rightNumber=typeof right==='number' ? right : null;
    if (leftNumber==null && rightNumber==null) cmp=0;
    else if (leftNumber==null) cmp=1;
    else if (rightNumber==null) cmp=-1;
    else cmp=leftNumber-rightNumber;
    if (leftNumber==null || rightNumber==null) return cmp || a.start_us-b.start_us || a.market.localeCompare(b.market);
  }
  if (cmp!==0) return direction==='asc' ? cmp : -cmp;
  return a.start_us-b.start_us || a.market.localeCompare(b.market);
}
function clampDateTime(value:string, cap?:string, floor?:string) {
  if (floor && value < floor) return floor;
  return cap && value > cap ? cap : value;
}
function JsonDetails({title,value}:{title:string;value:unknown}) {return <details className="border border-border rounded-md p-3"><summary className="cursor-pointer text-sm">{title}</summary><pre className="panel-scroll text-xs overflow-auto max-h-96 mt-3 whitespace-pre-wrap">{JSON.stringify(value,null,2)}</pre></details>;}
function axisNumber(value:number) {
  const abs=Math.abs(value);
  const digits=abs>=100?0:abs>=10?1:2;
  return value.toLocaleString(undefined,{maximumFractionDigits:digits});
}
function EquityChart({points}:{points:{time:string;pnl:number}[]}) {
  const [hover,setHover]=useState<number|null>(null);
  const reduce=useReducedMotion();
  if (!points.length) return null;
  const w=800,h=250,left=52,right=16,top=14,bottom=32;
  const plotW=w-left-right, plotH=h-top-bottom;
  const values=points.map(point=>point.pnl);
  const min=Math.min(0,...values), max=Math.max(0,...values), span=max-min||1;
  const x=(index:number)=>left+(index/Math.max(points.length-1,1))*plotW;
  const y=(value:number)=>top+(1-(value-min)/span)*plotH;
  const line=points.map((point,index)=>`${index?'L':'M'}${x(index).toFixed(1)},${y(point.pnl).toFixed(1)}`).join(' ');
  const area=`${line} L${x(points.length-1).toFixed(1)},${y(0).toFixed(1)} L${x(0).toFixed(1)},${y(0).toFixed(1)} Z`;
  const color=(points[points.length-1]?.pnl??0)>=0?'#34d399':'#fb7185';
  const yTicks=[0,1,2,3,4].map(step=>min+(span*step)/4);
  const xSlots=Math.min(4,points.length);
  const xTicks=Array.from({length:xSlots},(_,slot)=>{
    const index=xSlots===1?0:Math.round(slot*(points.length-1)/(xSlots-1));
    return {index,label:points[index].time};
  });
  const move=(event:MouseEvent<SVGSVGElement>)=>{
    const rect=event.currentTarget.getBoundingClientRect();
    const vx=((event.clientX-rect.left)/rect.width)*w;
    const index=Math.round(((vx-left)/plotW)*Math.max(points.length-1,1));
    setHover(Math.min(points.length-1,Math.max(0,index)));
  };
  const active=hover==null?null:points[hover];
  const tipLeft=hover==null?0:(x(hover)/w)*100;
  return <div className="relative mt-2">
    <svg viewBox={`0 0 ${w} ${h}`} className="w-full h-[230px]" onMouseMove={move} onMouseLeave={()=>setHover(null)}>
      {yTicks.map((tick,index)=> <g key={index}>
        <line x1={left} x2={w-right} y1={y(tick)} y2={y(tick)} stroke="rgba(255,255,255,0.08)" />
        <text x={left-8} y={y(tick)} textAnchor="end" dominantBaseline="middle" fill="currentColor" className="text-muted-foreground" fontSize="11">{axisNumber(tick)}</text>
      </g>)}
      <motion.path d={area} fill={color} initial={reduce?false:{opacity:0}} animate={{opacity:0.12}} transition={{duration:reduce?0:0.8,ease:EASE_OUT}} />
      <motion.path d={line} fill="none" stroke={color} strokeWidth="2" initial={reduce?false:{pathLength:0}} animate={{pathLength:1}} transition={{duration:reduce?0:1.05,ease:EASE_OUT}} />
      {xTicks.map(tick=> <text key={tick.index} x={x(tick.index)} y={h-8} textAnchor={tick.index===0?'start':tick.index===points.length-1?'end':'middle'} fill="currentColor" className="text-muted-foreground" fontSize="11">{tick.label}</text>)}
      {hover!=null && <>
        <line x1={x(hover)} x2={x(hover)} y1={top} y2={top+plotH} stroke={color} strokeOpacity="0.45" />
        <circle cx={x(hover)} cy={y(points[hover].pnl)} r="3.5" fill={color} />
      </>}
    </svg>
    {active && <div className="pointer-events-none absolute top-3 z-10 -translate-x-1/2 rounded border border-border bg-background/95 px-2 py-1 text-xs font-mono shadow-sm" style={{left:`${Math.min(82,Math.max(18,tipLeft))}%`}}>
      <div className="text-muted-foreground">{active.time}</div>
      <div className={active.pnl>=0?'text-emerald-400':'text-rose-400'}>{money(active.pnl)}</div>
    </div>}
  </div>;
}
function Statement({title,rows}:{title:string;rows:[string,string,string?][]}) {
  return <section className="rounded-2xl border border-border bg-card p-4">
    <h3 className="text-xs font-semibold uppercase tracking-widest text-muted-foreground mb-2">{title}</h3>
    {rows.map(([label,value,rowTone]) => <div key={label} className="flex items-baseline justify-between gap-3 py-1.5 border-t border-border/70 text-sm">
      <span className="text-muted-foreground">{label}</span>
      <span className={cn('font-mono text-right', rowTone)}>{value}</span>
    </div>)}
  </section>;
}
function inspectHref(config: Result['configuration'], slug: string) {
  const params = new URLSearchParams();
  params.set('strategy', String(config.strategy ?? ''));
  params.set('slug', slug);
  params.set('run', '1');
  for (const [key, value] of Object.entries((config.parameters as Record<string, number | string | null>) || {})) {
    params.set(`p.${key}`, value == null ? '' : String(value));
  }
  for (const [key, value] of Object.entries((config.execution_settings as ExecutionSettings | undefined) || {})) {
    params.set(`x.${key}`, String(value));
  }
  return `/replay/strategy?${params}`;
}

export default function BatchSimulation({active}:{active:boolean}) {
  const search=useCachedSearch(active);
  const [,navigate]=useLocation();const runId=new URLSearchParams(search).get('simulation');
  const [strategy,setStrategy]=useState('staleask');const [coin,setCoin]=useState('btc');const [duration,setDuration]=useState('5m');
  const series=`${coin}:${duration}`;
  const [start,setStart]=useState('');const [end,setEnd]=useState('');
  const [parameters,setParameters]=useState<Record<string,string>>({});
  const [execution,setExecution]=useState<Record<string,string>>({});
  const executionDefaultsKey=useRef<string|null>(null);
  const [pending,setPending]=useState(false);const [cancelling,setCancelling]=useState(false);const [error,setError]=useState('');const [page,setPage]=useState(0);const [filter,setFilter]=useState('all');
  const [sortField,setSortField]=useState<SortField>('start');const [sortDirection,setSortDirection]=useState<'asc'|'desc'>('asc');
  const [selectedMarket,setSelectedMarket]=useState<string|null>(null);
  const catalog=useStrategies({enabled:active});
  const selected=catalog.data?.strategies.find(s=>s.id===strategy);
  const executionFields=catalog.data?.execution_fields??[];
  const job=useQuery<Job>({queryKey:['batchSimulation',runId],queryFn:()=>api(`/runs/${runId}`),enabled:active && !!runId,
    refetchInterval:q=>active && isActiveStatus(q.state.data?.status ?? 'queued') ? 1500 : false});
  const result=useQuery<Result>({queryKey:['batchResult',runId],queryFn:()=>api(`/runs/${runId}/result`),enabled:active && job.data?.status==='completed'});
  useEffect(()=>{
    const savedJob=job.data;if(!savedJob)return;
    setStrategy(savedJob.strategy);const [asset,frame]=savedJob.series.split(':');setCoin(asset);setDuration(frame);
    setStart(savedJob.start.slice(0,16));setEnd(savedJob.end.slice(0,16));
    setParameters(Object.fromEntries(Object.entries(savedJob.parameters??{}).map(([key,value])=>[key,value == null ? '' : String(value)])));
    if(savedJob.execution){
      setExecution(Object.fromEntries(Object.entries(savedJob.execution).map(([key,value])=>[key,String(value)])));
      executionDefaultsKey.current=savedJob.strategy;
    }
  },[job.data?.id]);
  // Prefill delays and fill assumptions from the strategy whenever it changes; a restored run keeps the
  // settings it was submitted with.
  useEffect(()=>{
    if(!selected) return;
    if(executionDefaultsKey.current===strategy) return;
    executionDefaultsKey.current=strategy;
    setExecution(executionValues(executionFields,executionDefaults(selected,null)));
  },[selected,strategy,executionFields]);
  useEffect(()=>{
    if(runId || !selected?.available_start || !selected?.available_end) return;
    const floor=`${selected.available_start}T00:00`;
    const cap=`${selected.available_end}T00:00`;
    if(floor>=cap) return;
    const last=new Date(`${selected.available_end}T00:00:00Z`);
    last.setUTCDate(last.getUTCDate()-1);
    const latestStart=clampDateTime(last.toISOString().slice(0,16),cap,floor);
    setStart(current=>current ? clampDateTime(current,cap,floor) : latestStart);
    setEnd(current=>current ? clampDateTime(current,cap,floor) : cap);
  },[selected?.available_start,selected?.available_end,runId]);
  useEffect(()=>{setPage(0);setFilter('all');setSortField('start');setSortDirection('asc');setSelectedMarket(null);},[runId]);
  const handleSort=(field:SortField)=>{
    setPage(0);
    if (sortField===field) setSortDirection(direction=>direction==='asc'?'desc':'asc');
    else {setSortField(field);setSortDirection(NUMERIC_SORT.has(field)?'desc':'asc');}
  };
  const startFloor=selected?.available_start ? `${selected.available_start}T00:00` : undefined;
  const endCap=selected?.available_end ? `${selected.available_end}T00:00` : undefined;
  const submit=async()=>{
    setPending(true);setError('');
    try {
      const fields=selected?.parameters??[];
      const input=parameterValues(fields,parameters);
      const errors=[...parameterErrors(fields,input,strategy),...executionErrors(executionFields,execution)];
      if(errors.length) throw new Error(errors.join(' '));
      const values=parameterPayload(fields,input);
      const cappedStart=clampDateTime(start,endCap,startFloor);
      const cappedEnd=clampDateTime(end,endCap,startFloor);
      const next=await api<Job>('/simulations',{strategy,series,start:new Date(`${cappedStart}Z`).toISOString(),end:new Date(`${cappedEnd}Z`).toISOString(),book_policy:'book_first',parameters:values,execution:executionPayload(executionFields,execution)});
      const params=new URLSearchParams(search);params.delete('tab');params.set('simulation',next.id);navigate(`/replay/simulate?${params}`);
    } catch(e){setError(String(e));}finally{setPending(false);}
  };
  const stop=async()=>{
    if(!runId)return;
    setCancelling(true);setError('');
    try {
      await api(`/runs/${runId}/cancel`,{});
      await job.refetch();
    } catch(e){setError(String(e));}
    finally{setCancelling(false);}
  };
  const r=result.data;const s=r?.summary;
  const settings=r?.configuration.execution_settings as ExecutionSettings|undefined;
  const rows=useMemo(()=>{
    const filtered=r?.markets.filter(m=>filter==='all'||m.status===filter)??[];
    return [...filtered].sort((a,b)=>compareMarkets(a,b,sortField,sortDirection));
  },[r?.markets,filter,sortField,sortDirection]);
  const totalPages=Math.max(1,Math.ceil(rows.length/ROWS_PER_PAGE));
  const resultStrategy=catalog.data?.strategies.find(item=>item.id===r?.configuration.strategy);
  const canInspect=resultStrategy ? resultStrategy.chart_supported!==false : r?.configuration.chart_supported!==false;
  const busy=pending || isActiveStatus(job.data?.status);
  const winLabel='Win rate (resolved fills)';
  const openMarket=r?.markets.find(market=>market.market===selectedMarket)??null;
  const chart=r?.markets.map(market=>({time:new Date(market.start_us/1000).toISOString().slice(5,16).replace('T',' '),pnl:Number(market.cumulative_pnl)}))??[];
  const dailyMax=Math.max(...(r?.daily.map(day=>Math.abs(Number(day.pnl)))??[1]),1);
  const net=finite(s?.pnl_net);
  const upper=finite(s?.pnl_upper);
  const win=finite(s?.win_rate);
  const roc=finite(s?.return_on_entry_cost);
  return <div className="mx-auto max-w-[104rem] px-3 sm:px-6 lg:px-8">
    <div className="grid gap-4 lg:grid-cols-[300px_minmax(0,1fr)]">
      <aside className="panel-scroll h-fit rounded-2xl border border-border bg-card p-4 lg:sticky lg:top-16 lg:max-h-[calc(100vh-5rem)] lg:overflow-y-auto">
        <h2 className="mb-4 text-lg font-semibold">Simulate</h2>
        <form noValidate onSubmit={e=>{e.preventDefault();void submit();}} className="space-y-3">
          <label className="space-y-1 block"><FieldLabel>Strategy</FieldLabel><select aria-label="Simulation strategy" className={selectClass} value={strategy} onChange={e=>{setStrategy(e.target.value);setParameters({});}}>{catalog.data?.strategies.map(item=><option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
          <label className="space-y-1 block"><FieldLabel>Coin</FieldLabel><select aria-label="Coin" className={selectClass} value={coin} onChange={e=>{setCoin(e.target.value);if(!['btc','all'].includes(e.target.value))setDuration('5m');}}><option value="all">All coins</option>{['btc','eth','sol'].map(v=><option key={v} value={v}>{v.toUpperCase()}</option>)}</select></label>
          <label className="space-y-1 block"><FieldLabel>Duration</FieldLabel><select aria-label="Duration" className={selectClass} value={duration} onChange={e=>setDuration(e.target.value)}><option value="5m">5 minutes</option><option value="15m" disabled={!['btc','all'].includes(coin)}>15 minutes (BTC only)</option></select></label>
          {/* Phones: Start and End are two 44px settings rows under one RANGE label; the native picker opens on tap. */}
          <div className="space-y-3 max-sm:space-y-0">
            <div className="sm:hidden pb-1"><FieldLabel>Range</FieldLabel></div>
            <label className="space-y-1 block date-row"><span className="max-sm:hidden"><FieldLabel>Start (UTC, inclusive)</FieldLabel></span><span className="sm:hidden text-[15px] text-muted-foreground">Start</span><Input aria-label="Start UTC" required type="datetime-local" min={startFloor} max={endCap} step={series.endsWith('15m')?900:300} value={start} onInput={e=>setStart(clampDateTime(e.currentTarget.value,endCap,startFloor))} /><span className="sm:hidden text-[12px] text-muted-foreground">UTC</span></label>
            <label className="space-y-1 block date-row"><span className="max-sm:hidden"><FieldLabel>End (UTC, exclusive)</FieldLabel></span><span className="sm:hidden text-[15px] text-muted-foreground">End</span><Input aria-label="End UTC" required type="datetime-local" min={startFloor} max={endCap} step={series.endsWith('15m')?900:300} value={end} onInput={e=>setEnd(clampDateTime(e.currentTarget.value,endCap,startFloor))} /><span className="sm:hidden text-[12px] text-muted-foreground">UTC</span></label>
          </div>
          <p className="text-xs text-muted-foreground">{selected?.availability ?? 'Availability follows local PMData on disk.'}</p>
          {coin==='all' && <p className="text-sm text-muted-foreground">{duration==='5m'?'Includes BTC, ETH and SOL.':'Includes BTC only; ETH and SOL 15-minute markets are not supported.'} Coins share one account and capital limits.</p>}
          <p className="text-sm text-muted-foreground">{selected?.description}</p>
          <StrategyParameterFields
            className="sm:grid-cols-1 lg:grid-cols-1"
            fields={selected?.parameters ?? []}
            values={parameters}
            required
            onChange={(key, value) => setParameters((old) => ({ ...old, [key]: value }))}
          />
          <ExecutionSettingsFields
            fields={executionFields}
            values={execution}
            onChange={(key, value) => setExecution((old) => ({ ...old, [key]: value }))}
          />
          {selected?.trained_through && <p className="text-xs text-muted-foreground">Fitted or tuned on data through {selected.trained_through}; runs starting on or before that day are flagged IN-SAMPLE.</p>}
          <div className="flex flex-wrap gap-2">
            <Button type="submit" disabled={busy||!selected}>{pending?'Submitting…':busy?'Simulation running…':'Run simulation'}</Button>
            {busy && runId && !pending && <Button type="button" variant="destructive" disabled={cancelling} data-testid="button-stop-simulation" onClick={()=>void stop()}>{cancelling?'Stopping…':'Stop simulation'}</Button>}
          </div>
          {(error||catalog.error) && <p role="alert" className="text-destructive text-sm">{error||String(catalog.error)}</p>}
        </form>
      </aside>
      <main className="min-w-0 space-y-4">
        {(job.error||result.error) && <p role="alert" className="text-destructive">{String(job.error||result.error)}</p>}
        {job.data && <section className="rounded-2xl border border-border bg-card p-4 text-sm">
          <div role="status" className="flex flex-wrap items-start justify-between gap-3">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <AnimatedBadge status={badgeStatus(job.data.status)} size="sm">{statusText(job.data.status)}</AnimatedBadge>
                {Boolean(r?.configuration.in_sample) && <AnimatedBadge status="warning" size="sm">in-sample</AnimatedBadge>}
                <span className="text-xs text-muted-foreground">{job.data.series} · {job.data.start} → {job.data.end}</span>
              </div>
              {job.data.progress && <p className="mt-2 text-muted-foreground">{job.data.progress.stage} · {number(job.data.progress.completed_markets)}/{number(job.data.progress.total_markets)} market closes reached · {number(job.data.progress.events)} events · {number(job.data.progress.elapsed_seconds)}s</p>}
              {job.data.error && <p role="alert" className="mt-2 text-destructive">{job.data.error}</p>}
            </div>
            {busy && runId && !pending && <Button type="button" variant="destructive" size="sm" disabled={cancelling} data-testid="button-stop-run" onClick={()=>void stop()}>{cancelling?'Stopping…':'Stop'}</Button>}
          </div>
        </section>}
        {!job.data && !r && <div className="rounded-2xl border border-border bg-card p-8 text-sm text-muted-foreground">Run a simulation to see the account P&L, daily results, and market blotter.</div>}
        {job.data?.status==='completed' && !r && !result.error && <p className="text-sm text-muted-foreground">Loading results…</p>}
        {r && s && <>
          {Boolean(r.configuration.in_sample) && <p role="note" className="text-sm text-amber-600 dark:text-amber-400">This interval overlaps the data the strategy was fitted or tuned on (through {String(r.configuration.trained_through)}). Treat it as a fit check, not evidence.</p>}
          <div className="grid grid-cols-2 gap-3 xl:grid-cols-4">
            <KpiCard label="Net P&L" value={net} format={money} rowTone={tone(s.pnl_net)} delay={0} />
            <KpiCard label="Upper bound" value={upper} format={money} rowTone={tone(s.pnl_upper)} delay={0.06} />
            <KpiCard label={winLabel} value={win==null?null:win*100} format={n=>`${n.toFixed(2)}%`} rowTone="" delay={0.12} />
            <KpiCard label="Return on cost" value={roc==null?null:roc*100} format={n=>`${n.toFixed(2)}%`} rowTone={tone(s.return_on_entry_cost)} delay={0.18} />
          </div>
          <section className="rounded-2xl border border-border bg-card p-4">
            <h3 className="font-semibold">Cumulative P&L{Number(s.unresolved_filled_markets)>0?' (lower bound; unresolved settlements)':''}</h3>
            <EquityChart key={runId ?? 'none'} points={chart} />
            {r.daily.length>0 && <div className="mt-4 border-t border-border pt-4">
              <h3 className="font-semibold">Daily P&L</h3>
              <div className="panel-scroll mt-3 max-h-48 space-y-2 overflow-y-auto">{r.daily.map(day => <div key={day.date} className="grid grid-cols-[72px_1fr_auto] items-center gap-2 text-sm"><span className="font-mono text-xs text-muted-foreground">{day.date.slice(5)}</span><span className="h-2 overflow-hidden rounded-full bg-muted"><span className={cn('block h-full', Number(day.pnl)>=0?'bg-emerald-500':'bg-rose-500')} style={{width:`${(Math.abs(Number(day.pnl))/dailyMax)*100}%`}} /></span><span className={cn('font-mono text-xs', tone(day.pnl))}>{money(day.pnl)}</span></div>)}</div>
            </div>}
          </section>
          <div className="grid gap-3 lg:grid-cols-2 2xl:grid-cols-4">
            <Statement title="Returns" rows={[
              ['Net P&L (lower bound)', money(s.pnl_net), tone(s.pnl_net)],
              ['P&L upper bound', money(s.pnl_upper), tone(s.pnl_upper)],
              [winLabel, percent(s.win_rate)],
              ['Return on entry cost', percent(s.return_on_entry_cost), tone(s.return_on_entry_cost)],
              ['Profit factor', number(s.profit_factor)],
              ['Mean profit / losing market', `${money(s.average_profitable_market)} / ${money(s.average_losing_market)}`],
              ['Terminal-market drawdown', money(s.settled_market_drawdown), 'text-rose-500'],
            ]} />
            <Statement title="Activity" rows={[
              ['Scheduled markets', number(s.scheduled_markets)],
              ['Filled markets', number(s.filled_markets)],
              ['Attempts / unfilled', `${number(s.entry_attempts)} / ${number(s.unfilled_attempts)}`],
              ['Partial fills', number(s.partial_fills)],
              ['Shares', number(s.filled_shares)],
              ['Entry notional', money(s.entry_notional)],
              ['No signal', number(s.no_signal_markets)],
              ...Object.entries((s.rejection_reasons as Record<string,number>|undefined)??{}).map(([reason,count])=>[`Rejected: ${reason}`, number(count)] as [string,string]),
              ...Object.entries((s.skipped_signals as Record<string,number>|undefined)??{}).map(([reason,count])=>[`Signal not traded: ${reason}`, number(count)] as [string,string]),
            ]} />
            {settings && <Statement title="Execution" rows={[
              ['Market data delay', `${settings.data_delay_ms} ms`],
              ['Order delay', `${settings.order_delay_ms} ms`],
              ['Decision compute', `${settings.compute_ms} ms`],
              ['Fill confirmation', `${settings.ack_ms} ms`],
              ['Fees', settings.fees ? 'Taker 0.07 × p × (1−p)' : 'None'],
              ['Usable displayed depth', `${settings.usable_depth_pct}%`],
              ['Inconsistent books', settings.strict_books ? 'Rejected' : 'Tradable'],
              ['Max stake per market', money(settings.max_market_stake_usd)],
            ]} />}
            <Statement title="Costs and settlement" rows={[
              ['Fees', money(s.fees)],
              ['Rebates accrued', money(s.rebates)],
              ['Single-outcome resolution wins / losses', `${number(s.resolution_wins)} / ${number(s.resolution_losses)}`],
              ['Unresolved filled markets', number(s.unresolved_filled_markets)],
              ['Missing markets', number(s.missing_markets)],
              ['Simulation runtime', `${number(s.elapsed_seconds)}s`],
            ]} />
          </div>
          {s.legs != null && <div className="grid gap-3 sm:grid-cols-2">{Object.entries(s.legs as Record<string,Record<string,unknown>>).map(([leg,stats])=><div className="rounded-2xl border border-border bg-card p-4" key={leg}><h3 className="font-semibold capitalize">{leg} purchases</h3><p className="mt-1 text-sm text-muted-foreground">{number(stats.fills)} fills · {money(stats.notional)} notional · {money(stats.fees)} fees</p><p className={cn('mt-1 font-mono', tone(stats.pnl_lower))}>Net P&L {money(stats.pnl_lower)}{Number(stats.pnl_upper)!==Number(stats.pnl_lower)?` to ${money(stats.pnl_upper)}`:''}</p></div>)}</div>}
          <section className="rounded-2xl border border-border bg-card">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-4 py-3">
              <h3 className="font-semibold">Markets ({rows.length})</h3>
              <div className="flex flex-wrap items-center gap-2">
                <FilterPills value={filter} onChange={next=>{setFilter(next);setPage(0);}} />
                <select aria-label="Sort markets" className={selectClass+' max-w-44'} value={sortField} onChange={event=>{
                  const field=event.target.value as SortField;
                  setPage(0);
                  setSortField(field);
                  setSortDirection(NUMERIC_SORT.has(field)?'desc':'asc');
                }}>
                  {MARKET_COLUMNS.filter((column): column is {label:string;field:SortField} => column.field!=null).map(column=><option key={column.field} value={column.field}>{column.label}</option>)}
                </select>
                <Button type="button" variant="outline" size="sm" aria-label={sortDirection==='asc'?'Sort ascending':'Sort descending'} onClick={()=>handleSort(sortField)}>{sortDirection==='asc'?'Asc':'Desc'}</Button>
              </div>
            </div>
            <div className="divide-y divide-border">
              {rows.length===0 ? <p className="px-4 py-8 text-center text-sm text-muted-foreground">No markets match this filter</p> : rows.slice(page*ROWS_PER_PAGE,(page+1)*ROWS_PER_PAGE).map(market=>{
                const pnl=Number(market.pnl_lower);
                const unresolved=market.winner==null && Number(market.filled_shares)>0;
                const pnlText=unresolved?`${money(market.pnl_lower)} to ${money(market.pnl_upper)}`:money(market.pnl_lower);
                const pnlTone=unresolved?'text-muted-foreground':pnl>0?'text-emerald-500':pnl<0?'text-rose-500':'text-muted-foreground';
                return <div key={market.market} className={cn('flex items-center gap-3 px-4 py-3 hover:bg-muted/40', selectedMarket===market.market && 'bg-primary/10')}>
                  <button type="button" className="min-w-0 flex-1 text-left" onClick={()=>setSelectedMarket(market.market)}>
                    <span className="block truncate font-mono text-xs">{market.market}</span>
                    <span className="text-[11px] text-muted-foreground">{new Date(market.start_us/1000).toISOString().slice(0,16).replace('T',' ')} UTC{market.mismatch_affected?' · mismatch':''} · {market.outcome??'—'} / {market.winner??'unresolved'}</span>
                  </button>
                  <AnimatedBadge status={badgeStatus(market.status)} size="sm" className="w-fit">{statusText(market.status)}</AnimatedBadge>
                  {canInspect
                    ? <a className="shrink-0 text-sm underline" title="Open a Strategy chart for this market and generate it automatically." href={inspectHref(r.configuration,market.market)} target="_blank" rel="noreferrer">Inspect</a>
                    : <span className="shrink-0 text-xs text-muted-foreground" title="Chart replay is unavailable for this strategy.">Details</span>}
                  <button type="button" className={cn('w-28 shrink-0 text-right font-mono text-sm sm:w-40', pnlTone)} onClick={()=>setSelectedMarket(market.market)}>{pnlText}</button>
                </div>;
              })}
            </div>
            {totalPages>1 && (
              <div className="flex items-center justify-between border-t border-border px-4 py-3">
                <div className="flex-1 text-sm text-muted-foreground">{rows.length} market(s) total.</div>
                <div className="flex items-center space-x-6 lg:space-x-8">
                  <div className="flex w-[100px] items-center justify-center text-sm font-medium">Page {page+1} of {totalPages}</div>
                  <div className="flex items-center space-x-2">
                    <Button variant="outline" size="icon" className="hidden size-8 lg:flex" onClick={()=>setPage(0)} disabled={page<=0}><span className="sr-only">Go to first page</span><ChevronsLeft className="h-4 w-4" /></Button>
                    <Button variant="outline" size="icon" className="size-8" onClick={()=>setPage(p=>Math.max(0,p-1))} disabled={page<=0}><span className="sr-only">Go to previous page</span><ChevronLeft className="h-4 w-4" /></Button>
                    <Button variant="outline" size="icon" className="size-8" onClick={()=>setPage(p=>Math.min(totalPages-1,p+1))} disabled={page>=totalPages-1}><span className="sr-only">Go to next page</span><ChevronRight className="h-4 w-4" /></Button>
                    <Button variant="outline" size="icon" className="hidden size-8 lg:flex" onClick={()=>setPage(totalPages-1)} disabled={page>=totalPages-1}><span className="sr-only">Go to last page</span><ChevronsRight className="h-4 w-4" /></Button>
                  </div>
                </div>
              </div>
            )}
          </section>
          <Collapsible className="rounded-2xl border border-border bg-card">
            <CollapsibleTrigger className="rounded-2xl px-4">
              Notes, downloads, and raw summary
              <CollapsibleIndicator />
            </CollapsibleTrigger>
            <CollapsibleContent contentClassName="space-y-3 px-4 pb-4">
              <div className="space-y-1 text-sm text-muted-foreground">{r.notes.map(note=><p key={note}>{note}</p>)}</div>
              <div className="flex flex-wrap gap-4 text-sm">{['results.json','manifest.json','ledger.jsonl.gz'].map(name=><a key={name} className="underline" href={`/api/backtesting/runs/${runId}/artifacts/${name}`} download>Download {name}</a>)}</div>
              <JsonDetails title="Full summary and execution diagnostics" value={s}/>
              <JsonDetails title="Configuration used for this result" value={r.configuration}/>
              <JsonDetails title="Data coverage and missing files" value={{coverage:r.coverage,missing_files:r.missing_files}}/>
            </CollapsibleContent>
          </Collapsible>
        </>}
      </main>
    </div>
    <AnimatePresence>
      {r && openMarket && <motion.div key={openMarket.market} className="fixed inset-0 z-[60] flex justify-end bg-black/50" initial={{opacity:0}} animate={{opacity:1}} exit={{opacity:0}} onClick={()=>setSelectedMarket(null)}>
        <motion.aside role="dialog" aria-label="Market details" className="panel-scroll h-full w-full max-w-md overflow-y-auto border-l border-border bg-card p-4" initial={{x:48,opacity:0}} animate={{x:0,opacity:1}} exit={{x:32,opacity:0}} transition={SPRING_PANEL} onClick={event=>event.stopPropagation()}>
          <div className="mb-3 flex items-center justify-between">
            <h2 className="font-semibold">Market details</h2>
            <button type="button" className="text-sm text-muted-foreground" onClick={()=>setSelectedMarket(null)}>Close</button>
          </div>
          <div className="space-y-3 text-sm">
            <div>
              <div className="break-all font-mono text-xs">{openMarket.market}</div>
              <div className="mt-1 text-xs text-muted-foreground">{new Date(openMarket.start_us/1000).toISOString().replace('T',' ').slice(0,16)} UTC</div>
            </div>
            <dl className="grid grid-cols-2 gap-3 text-sm">
              <div><dt className="text-xs text-muted-foreground">Status</dt><dd className="mt-1"><AnimatedBadge status={badgeStatus(openMarket.status)} size="sm" className="w-fit">{statusText(openMarket.status)}{openMarket.mismatch_affected?' · mismatch':''}</AnimatedBadge></dd></div>
              <div><dt className="text-xs text-muted-foreground">Bought / winner</dt><dd>{openMarket.outcome??'—'} / {openMarket.winner??'unresolved'}</dd></div>
              <div><dt className="text-xs text-muted-foreground">Shares</dt><dd className="font-mono">{number(openMarket.filled_shares)}</dd></div>
              <div><dt className="text-xs text-muted-foreground">Entry</dt><dd className="font-mono">{openMarket.average_entry_price==null?'—':`${number(Number(openMarket.average_entry_price)*100)}¢`}</dd></div>
              <div><dt className="text-xs text-muted-foreground">Fees</dt><dd className="font-mono">{money(openMarket.fees)}</dd></div>
              <div><dt className="text-xs text-muted-foreground">Net P&L</dt><dd className={cn('font-mono', openMarket.winner==null && Number(openMarket.filled_shares)>0?'text-muted-foreground':tone(openMarket.pnl_lower))}>{openMarket.winner==null && Number(openMarket.filled_shares)>0?`${money(openMarket.pnl_lower)} to ${money(openMarket.pnl_upper)}`:money(openMarket.pnl_lower)}</dd></div>
            </dl>
            <pre className="panel-scroll max-h-80 overflow-auto whitespace-pre-wrap rounded-md border border-border p-2 text-[11px]">{JSON.stringify({signal:openMarket.signal,decision:openMarket.decision,orders:openMarket.orders,fills:openMarket.fills},null,2)}</pre>
            {canInspect
              ? <a className="inline-flex h-9 items-center rounded-md bg-primary px-3 text-sm text-primary-foreground" href={inspectHref(r.configuration, openMarket.market)} target="_blank" rel="noreferrer">Inspect chart</a>
              : <span className="text-muted-foreground" title="Chart replay is unavailable for this strategy.">Details only</span>}
          </div>
        </motion.aside>
      </motion.div>}
    </AnimatePresence>
  </div>;
}
