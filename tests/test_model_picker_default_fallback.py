"""An automatic fallback must not prevent resolving the configured default."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.helpers.js_modules import js_function_source

ROOT = Path(__file__).resolve().parents[1]
PICKER = (ROOT / 'static/js/modelPicker.js').read_text()


@pytest.mark.skipif(not shutil.which('node'), reason='node not installed')
@pytest.mark.parametrize('case', ['fallback', 'manual', 'default', 'session', 'manual-during-fetch', 'no-default'])
def test_configured_default_and_selection_ownership(case):
    source = '\n'.join(js_function_source(name, PICKER) for name in [
        '_ensureDefaultPendingChat', '_ensureModelCacheForFallback', '_firstAvailableModel',
        '_endpointRemoved', '_forgetRemovedDefault',
    ])
    script = r'''
const source = JSON.parse(process.argv[1]), mode = process.argv[2];
let pending = {url:'http://models/v1/chat/completions',modelId:'first',endpointId:'shared',source:'fallback'};
if (mode === 'manual' || mode === 'default') pending.source = mode;
const initial = {...pending};
const configured = {endpoint_url:pending.url,model:'preferred',endpoint_id:'shared'};
let fetches = 0, updates = 0;
const _deps = {getCurrentSessionId:()=> mode === 'session' ? 'existing' : null,
 getPendingChat:()=>pending,setPendingChat:value=>{pending=value;}};
const window = {modelsModule:{getCachedItems:()=>[{url:initial.url,models:['first','preferred'],endpoint_id:'shared'}]}};
const localStorage = {setItem(){}};
const API_BASE = 'http://app';
let _defaultChatPickInFlight = false, _defaultPendingSeq = 0;
function updateModelPicker(){updates++;}
async function fetch(){fetches++; if(mode==='manual-during-fetch') pending={...initial,modelId:'chosen',source:'manual'};
 return {ok:true,json:async()=>mode==='no-default'?{}:configured};}
// All helpers share the same lexical dependencies as the production function.
eval(source.replace('async function _ensureDefaultPendingChat','globalThis.ensureDefault = async function'));
await globalThis.ensureDefault();
console.log(JSON.stringify({pending,fetches,updates,inFlight:_defaultChatPickInFlight}));
'''
    # Script is a module so async fetch ordering is exercised without a browser shim.
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(source), case],
                            cwd=ROOT, capture_output=True, text=True, check=True, timeout=15)
    data = json.loads(result.stdout)
    assert data['inFlight'] is False
    if case == 'fallback':
        assert data['pending']['modelId'] == 'preferred'
        assert data['pending']['source'] == 'default'
        assert data['fetches'] == 1
    elif case == 'manual-during-fetch':
        assert data['pending']['modelId'] == 'chosen'
        assert data['pending']['source'] == 'manual'
    else:
        assert data['pending']['modelId'] == 'first'
        assert data['pending']['source'] == (case if case in {'manual', 'default'} else 'fallback')
        assert data['fetches'] == (1 if case == 'no-default' else 0)


@pytest.mark.skipif(not shutil.which('node'), reason='node not installed')
def test_cached_default_updates_visible_picker_after_fallback():
    names = ['_ensureDefaultPendingChat', '_ensureModelCacheForFallback', '_firstAvailableModel', '_modelExists', 'updateModelPicker',
             '_endpointRemoved', '_forgetRemovedDefault', '_checkSelectionOnceLoaded']
    source = '\n'.join(js_function_source(name, PICKER).removeprefix('export ') for name in names)
    script = r'''
let pending={url:'http://models/v1/chat/completions',modelId:'first',endpointId:'shared',source:'fallback'};
const _deps={getCurrentSessionId:()=>null,getSessions:()=>[],getPendingChat:()=>pending,setPendingChat:value=>{pending=value;}};
const label={textContent:''};
const document={getElementById:id=>id==='model-picker-label'?label:null};
const window={__odysseusDefaultChat:{endpoint_url:pending.url,endpoint_id:'shared',model:'preferred'},
 modelsModule:{getCachedItems:()=>[{url:pending.url,endpoint_id:'shared',models:['first','preferred']}]}};
const localStorage={setItem(){}};
let _defaultChatPickInFlight=false,_defaultPendingSeq=0,_autoSelectingDefault=false,_selectionCheckQueued=false;
function providerLogo(){return null;}function providerLabel(){return 'Fixture';}function _updateReasoningEffortUI(){}
eval(JSON.parse(process.argv[1])+'\nupdateModelPicker();');
console.log(JSON.stringify({pending,label:label.textContent}));
'''
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(source)],
                            cwd=ROOT, capture_output=True, text=True, check=True, timeout=15)
    data = json.loads(result.stdout)
    assert data['pending']['modelId'] == 'preferred'
    assert 'preferred' in data['label']


@pytest.mark.skipif(not shutil.which('node'), reason='node not installed')
@pytest.mark.parametrize('kind', ['manual', 'default', 'fallback', 'session'])
@pytest.mark.parametrize('state,label', [
    ('removed', 'Select model'), ('offline', 'gone-model'), ('not-loaded', 'gone-model'),
])
def test_removed_endpoint_leaves_the_picker(kind, state, label):
    names = ['_ensureDefaultPendingChat', '_ensureModelCacheForFallback', '_firstAvailableModel', '_modelExists', 'updateModelPicker',
             '_endpointRemoved', '_forgetRemovedDefault', '_checkSelectionOnceLoaded']
    source = '\n'.join(js_function_source(name, PICKER).removeprefix('export ') for name in names)
    script = r'''
const [source, kind, state] = [JSON.parse(process.argv[1]), process.argv[2], process.argv[3]];
const url='http://gone:8000/v1/chat/completions';
let pending=kind==='session'?null:{url,modelId:'gone-model',endpointId:'old',source:kind};
const sessions=kind==='session'?[{id:'s',model:'gone-model',endpoint_url:url,endpoint_id:'old'}]:[];
const _deps={getCurrentSessionId:()=>kind==='session'?'s':null,getSessions:()=>sessions,getPendingChat:()=>pending,setPendingChat:value=>{pending=value;}};
const label={textContent:''};
const document={getElementById:id=>id==='model-picker-label'?label:null};
const items=state==='offline'?[{url,endpoint_id:'old',models:['gone-model'],offline:true}]:[];
const stale={endpoint_url:url,endpoint_id:'old',model:'gone-model'};
const window={location:{origin:'http://app'},__odysseusDefaultChat:kind==='default'?stale:null,
 modelsModule:{getCachedItems:()=>items,hasLoadedItems:()=>state!=='not-loaded',refreshModels:async()=>{}}};
const localStorage={getItem:()=>null,setItem(){},removeItem(){}};
const API_BASE='http://app';
let fetches=0;
async function fetch(){ if(++fetches>5) throw Error('loop'); return {ok:true,json:async()=>kind==='default'?stale:{}}; }
let _defaultChatPickInFlight=false,_defaultPendingSeq=0,_autoSelectingDefault=false,_selectionCheckQueued=false;
function providerLogo(){return null;}function _updateReasoningEffortUI(){}
eval(source+'\nupdateModelPicker();');
await new Promise(r=>setTimeout(r,30));
console.log(JSON.stringify({label:label.textContent,fetches}));
'''
    result = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(source), kind, state],
                            cwd=ROOT, capture_output=True, text=True, check=True, timeout=15)
    data = json.loads(result.stdout)
    if not (kind == 'fallback' and state == 'offline'):
        assert data['label'] == label
    assert data['fetches'] <= 2
