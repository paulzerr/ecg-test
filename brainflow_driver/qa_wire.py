"""Independent literal GSP reassembly against native recording files."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from ecg_recorder.brainflow_format import file_batches
from ecg_recorder.store import atomic_json

def check(path):
    path=Path(path);prefix="";directory=path
    if path.is_file():
        session=json.loads(path.read_text());complete=session['completion'];segments=session['segments']
        directory=path.parent;name=session['name']
        if Path(name).name!=name:raise ValueError('Invalid recording basename')
        prefix=name+'_';keys=session['metadata']['streams']
        snapshots=[(Path(item['name']),item['state']) for item in session['device_before'] if item['name'].startswith('sensor-before-')]
        rows=iter(session['diagnostics_log'])
    else:
        complete=json.loads((path/'completion.json').read_text());segments=json.loads((path/'segments.json').read_text())
        keys=[key for key in ('ecg','acc') if (path/f'{key}.tsv').exists()]
        snapshots=[(file,json.loads(file.read_text())) for file in (path/'device-before').glob('sensor-before-*.json')]
        rows=(json.loads(line) for line in (path/'debug.jsonl').open())
    plans={}
    native=complete.get('native',{}).get('transport')=='native_gsp'
    for plan_path,plan in snapshots:
        generation=int(plan_path.stem.split('-')[2]) if 'planned' in plan else segments[0]['generation']
        items=plan.get('planned',plan.get('planned_subscriptions',[]))
        plans[generation]={bytes.fromhex(s['subscribe_hex'])[1]:('ecg',16,4) if s['path'].startswith('/Meas/ECG/') else ('acc',8,12) for s in items}
    pending={};decoded={'ecg':[],'acc':[]};errors=[];notifications=Counter()
    for row in rows:
        if row['kind']!='notification':continue
        raw=bytes.fromhex(row['raw']);notifications[raw[0]]+=1
        if raw[0] not in (2,3):continue
        candidates=[s for s in segments if s['started_monotonic_ns']<=row['monotonic_ns']]
        if not candidates:errors.append('data before segment');continue
        generation=candidates[-1]['generation'];ref=raw[1]
        if ref not in plans[generation]:errors.append(f'unknown reference {generation}:{ref}');continue
        key,n,width=plans[generation][ref];token=(generation,ref)
        if raw[0]==2:
            if token in pending:errors.append('replaced incomplete batch')
            body=raw[2:];mono=row['monotonic_ns'];utc=row['utc_ns']
        else:
            if token not in pending:errors.append('orphan continuation');continue
            fragment,mono,utc=pending.pop(token);body=fragment+raw[2:]
        if len(body)<4+n*width:
            pending[token]=(body,mono,utc);continue
        if len(body)!=4+n*width:errors.append('incorrect wire batch length');continue
        decoded[key].append((generation,raw[1:2]+body[:4],body[4:],mono,utc))
    output={}
    for key in keys:
        file=[(g,b.protocol,b.data,b.monotonic_ns,b.utc_ns) for b,_,_,g in file_batches(directory/f'{prefix}{key}.tsv',key)]
        wire=decoded[key]
        # Raw diagnostic callbacks may include an ignored prefix/tail at Stop or
        # between generations. Every saved batch must match its exact raw source;
        # separately count any complete raw batch omitted inside a saved segment.
        identity=lambda item:item if native else item[:3]
        positions={identity(item):i for i,item in enumerate(wire)}
        selected=[positions.get(identity(item)) for item in file]
        all_found=all(i is not None for i in selected)
        missing_inside=0
        for generation in {item[0] for item in file}:
            chosen=[p for item,p in zip(file,selected) if item[0]==generation and p is not None]
            if chosen:
                expected=[i for i in range(min(chosen),max(chosen)+1) if wire[i][0]==generation]
                missing_inside+=len(set(expected)-set(chosen))
        output[key]={'file_samples':sum(len(v[2])//(4 if key=='ecg' else 12) for v in file),
            'file_batches':len(file),'wire_batches':len(wire),
            'all_saved_bytes_device_anchors_references_and_generations_exact':all_found,
            'saved_host_clocks_equal_raw_log_receipts':all_found and all(a[3:]==wire[i][3:] for a,i in zip(file,selected)),
            'receipt_clock_note':'Native uses the same receipt stamp; Python stamps decoded batches shortly after its raw log callback',
            'wire_batch_order_matches':all_found and selected==sorted(selected),
            'wire_complete_batches_omitted_inside_saved_segments':missing_inside,
            'wire_complete_batches_outside_saved_range':len(wire)-len(file)-missing_inside,
            'file_native_sha256':hashlib.sha256(b''.join(v[2] for v in file)).hexdigest()}
    report={'session':str(path),'decoder':'independent literal reassembly, fixed advertised ECG16/ACC8 shapes',
        'notification_kinds':dict(notifications),'errors':errors,'incomplete_raw_batches':len(pending),
        'diagnostics':complete['diagnostics'],'streams':output,
        'all_saved_data_exact_and_no_internal_omissions':not errors and all(
            v['all_saved_bytes_device_anchors_references_and_generations_exact'] and
            (not native or v['saved_host_clocks_equal_raw_log_receipts']) and
            v['wire_batch_order_matches'] and v['wire_complete_batches_omitted_inside_saved_segments']==0 for v in output.values())}
    return report

if __name__=='__main__':
    report=check(Path(sys.argv[1]));target=Path(sys.argv[2]);atomic_json(target,report)
    print(json.dumps(report,indent=2))
    raise SystemExit(0 if report['all_saved_data_exact_and_no_internal_omissions'] and report['diagnostics']['complete'] else 1)
