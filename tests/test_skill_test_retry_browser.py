"""A skill test that ended in an error must offer a fresh run."""
import json
import os
from pathlib import Path
import shutil
import subprocess

from bs4 import BeautifulSoup
import pytest


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("status", ["error", "cancelled"])
def test_failed_skill_test_can_be_retried(tmp_path, width, status):
    if not shutil.which("node"):
        pytest.skip("node not installed")
    repo = Path(__file__).resolve().parents[1]
    index = BeautifulSoup((repo / "static/index.html").read_text(encoding="utf-8"), "html.parser")
    modal = index.select_one("#memory-modal")
    modal["class"] = [value for value in modal.get("class", []) if value != "hidden"]
    for panel in modal.select("[data-memory-panel]"):
        classes = set(panel.get("class", []))
        if panel["data-memory-panel"] == "skills":
            classes.discard("hidden")
        else:
            classes.add("hidden")
        panel["class"] = sorted(classes)
    styles = "".join(str(node) for node in index.select('link[rel="stylesheet"]'))
    document = tmp_path / "skills.html"
    document.write_text(styles + str(modal) + str(index.select_one("#toast")), encoding="utf-8")
    script = r"""
const fs=require('node:fs'), assert=require('node:assert/strict');
let chromium;
try { ({chromium}=require('playwright')); }
catch(e) { if(e.code==='MODULE_NOT_FOUND')process.exit(77); throw e; }
(async()=>{
 const browser=await chromium.launch({headless:true});
 try{
  const origin=process.env.ODYSSEUS_TEST_STATIC_ORIGIN, failed=process.argv[3];
  const page=await browser.newPage({viewport:{width:Number(process.argv[2]),height:900}});
  page.setDefaultTimeout(4000);
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  let starts=0;
  const failedJob={status:failed,log:[{type:'say',text:'Failed fixture output'}],
   verdict:{verdict:'unknown',confidence:0,summary:'Provider failed',issues:[]}};
  const passedJob={status:'done',log:[{type:'say',text:'Fresh fixture output'}],
   verdict:{verdict:'pass',confidence:0.95,summary:'Fresh verdict',issues:[]}};
  await page.route(origin+'/api/**',async route=>{
   const path=new URL(route.request().url()).pathname;
   let data={};
   if(path==='/api/skills')data={skills:[{name:'fixture-retry',description:'Retry fixture',status:'draft',source:'user',confidence:0.9,audit_verdict:'pass',procedure:['Step']}]};
   else if(path.endsWith('/markdown'))data={markdown:'---\nname: fixture-retry\n---\n\n## Procedure\nStep'};
   else if(path.endsWith('/test-status'))data=starts?passedJob:failedJob;
   else if(path.endsWith('/test')){starts++;data={ok:true,status:'running'};}
   else if(path.endsWith('/audit-all/status'))data={status:'none'};
   await route.fulfill({contentType:'application/json',body:JSON.stringify(data)});
  });
  await page.goto(origin+'/static/js/storage.js');
  await page.setContent(fs.readFileSync(process.argv[1],'utf8'));
  await page.evaluate(async()=>{const skills=await import('/static/js/skills.js');await skills.loadSkills();});
  const card=page.locator('.skill-card[data-skill-name="fixture-retry"]');
  const badge=await card.locator('.skill-pill-verdict').evaluateAll(nodes=>nodes.map(n=>n.title));
  await card.locator('.skill-card-name').click();
  await card.getByRole('button',{name:'Test',exact:true}).click();
  await card.getByText('Failed fixture output',{exact:true}).waitFor();
  assert.equal(starts,0,'Opening the last result must not start a run');
  assert.deepEqual(await card.locator('.skill-pill-verdict').evaluateAll(nodes=>nodes.map(n=>n.title)),badge,
   'A failed run is not a verdict and must not change the badge');
  assert.equal(await card.locator('[data-act="approve"]').count(),0);
  const retry=card.getByRole('button',{name:'Retry',exact:true});
  await retry.waitFor();
  assert(await retry.evaluate(button=>{
   const bounds=button.getBoundingClientRect(),card=button.closest('.skill-card').getBoundingClientRect();
   return bounds.left>=card.left&&bounds.right<=card.right;
  }),'Retry must fit inside the card');
  await retry.click();
  await card.getByText('Fresh verdict',{exact:true}).waitFor();
  assert.equal(starts,1);
  assert.equal(await card.getByText('Failed fixture output',{exact:true}).count(),0);
  assert.equal(await card.getByRole('button',{name:'Retry',exact:true}).count(),1);
  assert.deepEqual(errors,[]);
  console.log(JSON.stringify({starts}));
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    result = subprocess.run(["node", "-e", script, str(document), str(width), status],
                            cwd=repo, env=os.environ.copy(), capture_output=True,
                            text=True, timeout=45)
    if result.returncode == 77:
        pytest.skip("playwright not installed")
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["starts"] == 1
