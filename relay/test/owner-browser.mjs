// Optional browser part of multi-pc-runtime.mjs. All HTTP requests are sent
// through that test's proxy to the real isolated worker, never to the internet.
import assert from 'node:assert/strict';
import path from 'node:path';
import {createRequire} from 'node:module';
import {randomBytes,createHash} from 'node:crypto';

export async function review({call, ORIGIN, settings, dir, device, client, grantForBrowser}) {
  const {chromium}=createRequire(import.meta.url)('playwright');
  const browser=await chromium.launch({executablePath:process.env.CHROME_BIN,headless:true});
  try {
    const errors=[];
    for(const mobile of [false,true]) {
      const viewport=mobile?{width:375,height:812}:{width:1280,height:860};
      const context=await browser.newContext({viewport,hasTouch:mobile,isMobile:mobile,
        colorScheme:mobile?'dark':'light',reducedMotion:'reduce'});
      const page=await context.newPage();
      page.setDefaultTimeout(15000);
      page.on('pageerror',e=>errors.push(e.name+' '+(e.stack?.match(/winhand\.js:\d+:\d+/)?.[0]??'')));
      let mode='normal',release,ready,renameCount=0;
      const posts=[];
      await context.route('**/*',async route=>{
        const req=route.request(),url=new URL(req.url());
        if(url.origin==='https://client.example'&&url.pathname==='/callback')
          return route.fulfill({contentType:'text/plain',body:url.searchParams.get('error')??'unexpected'});
        if(url.origin!==ORIGIN) return route.abort();
        if(url.pathname==='/status.json'){
          if(mode==='error') return route.fulfill({status:503,body:'unavailable'});
          if(mode==='delay') await new Promise(r=>{release=r;ready()});
        }
        const headers=await req.allHeaders();
        for(const name of ['host','content-length','accept-encoding','connection']) delete headers[name];
        const response=await call(url.pathname+url.search,{method:req.method(),headers,body:req.postData()});
        if(req.method()==='POST'&&['/access','/revoke'].includes(url.pathname)){
          posts.push([url.pathname,response.status]);
          if(mode==='lost-access')return route.abort();
        }
        if(url.pathname==='/authorize'&&req.method()==='POST'){
          assert.equal(response.status,302,'consent refusal (origin matches: '+(headers.origin===ORIGIN)+')');
          const target=new URL(response.headers.get('location'));
          assert.equal(target.origin,'https://client.example');
          assert.equal(target.searchParams.get('error'),'access_denied');
        }
        if(url.pathname==='/rename'&&mode==='lost'){
          renameCount++;
          assert.equal(response.status,303);
          return route.abort();
        }
        const out=Object.fromEntries(response.headers);
        for(const name of ['transfer-encoding','connection','content-length']) delete out[name];
        await route.fulfill({status:response.status,headers:out,body:Buffer.from(await response.arrayBuffer())});
      });
      const shot=async name=>{
        const suffix=mobile?'mobile':'desktop';
        const overflow=await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth);
        assert.ok(overflow<=0,name+' overflow: '+overflow);
        await page.screenshot({path:path.join(dir,name+'-'+suffix+'.png'),fullPage:true,
          mask:[page.locator('.digits'),page.locator('input[type=password]')]});
      };
      const button=(name,scope=page)=>scope.getByRole('button',{name,exact:true});
      const click=locator=>mobile?locator.tap():locator.click();
      const login=async()=>{
        const pass=page.locator('input[name=passphrase]').first();
        await pass.fill(settings.OWNER_PASSPHRASE);
        if (mobile) await click(button('登录管理中心')); else await pass.press('Enter');
      };
      await page.goto(ORIGIN+'/');
      await shot('landing');
      const request=await (await device('start',{name:'browser-test',system:'Windows 11'})).json();
      await page.goto(request.verify_url);
      assert.ok(!(await page.locator('body').innerText()).includes('browser-test'));
      await login();
      await page.getByText('browser-test',{exact:true}).waitFor();
      await shot('confirmation');
      await click(button('拒绝'));
      await page.getByText('已拒绝添加').waitFor();
      assert.equal((await (await device('poll',request)).json()).state,'denied');
      for (const path of ['/pc/alpha/mcp','/fleet/mcp']) {
        const params=new URLSearchParams({client_id:client.client_id,redirect_uri:'https://client.example/callback',
          response_type:'code',scope:'winhand',state:'denied',resource:ORIGIN+path,code_challenge_method:'S256',
          code_challenge:createHash('sha256').update(randomBytes(32)).digest('base64url')});
        await page.goto(ORIGIN+'/authorize?'+params);
        await button('授权访问').waitFor();
        assert.ok((await page.locator('body').innerText()).includes('https://client.example/callback'));
        await shot(path.startsWith('/fleet')?'consent-fleet':'consent-single');
        await click(button('拒绝'));
        await page.getByText('access_denied').waitFor();
        assert.equal(new URL(page.url()).searchParams.get('state'),'denied');
      }
      await page.goto(ORIGIN+'/manage');
      const alpha=page.locator('article[data-pc=alpha]'),beta=page.locator('article[data-pc=beta]');
      await click(button('连接地址',alpha));
      await page.evaluate(()=>Object.defineProperty(navigator,'clipboard',{value:{writeText:async()=>{throw Error()}}}));
      await click(button('复制',alpha));
      await button('请手动复制',alpha).waitFor();
      assert.equal(await page.evaluate(()=>String(getSelection())),ORIGIN+'/pc/alpha/mcp');
      await page.evaluate(()=>navigator.clipboard.writeText=async text=>window.copied=text);
      await click(button('请手动复制',alpha));
      await button('已复制',alpha).waitFor();
      assert.equal(await page.evaluate(()=>window.copied),ORIGIN+'/pc/alpha/mcp');
      await shot('devices');
      for (const width of [320,360,412,640,641,768,800,1024,1280]) {
        await page.setViewportSize({...viewport,width});
        assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'devices overflow at '+width);
      }
      await page.setViewportSize(viewport);
      if (!mobile) {
        mode='delay';
        const delayed=new Promise(r=>ready=r);
        await delayed;
        await click(beta.locator('[data-select]'));
        mode='error';
        const arrival=page.waitForResponse('**/status.json');
        release();await arrival;
        assert.equal(await page.locator('#dest').innerText(),'beta');
        await page.locator('#signal').getByText(/暂时/).waitFor({timeout:9000});
        mode='normal';
        await page.locator('#signal').getByText(/已连接/).waitFor({timeout:9000});
      }
      await click(button('管理',beta));
      await beta.locator('input[name=label]').fill('工作电脑'.repeat(12));
      await click(button('保存显示名',beta));
      await page.locator('#dest').getByText(/工作电脑/).waitFor();
      await shot('long-label');
      await click(button('管理',beta));
      mode='lost';
      await beta.locator('input[name=label]').fill('已保存但未收到回应');
      await beta.locator('form').evaluate(form=>{form.requestSubmit();form.requestSubmit()});
      const verify=page.getByRole('link',{name:'重新核对实际状态'});
      await verify.waitFor();
      assert.equal(renameCount,1);
      mode='normal';
      await click(verify);
      await beta.getByText('已保存但未收到回应').waitFor();
      await click(page.getByRole('link',{name:'客户端',exact:true}));
      await page.getByRole('heading',{name:'客户端授权'}).waitFor();
      // Start on the exact same path and fragment as the POST's destination.
      // A fragment-only navigation leaves a disabled form with an obsolete revision.
      const id=await grantForBrowser();
      await page.goto(ORIGIN+'/manage#clients');
      const loginRow=page.locator('details').filter({has:page.locator('p>code').filter({hasText:id})});
      const scope=loginRow.locator('select[name="access:beta"]');
      const expand=async()=>{
        await page.getByRole('heading',{name:'客户端授权'}).waitFor();
        await click(loginRow.locator('summary').first());
        await scope.waitFor();
      };
      await expand();
      assert.equal(await scope.inputValue(),'none');
      await scope.selectOption('read');
      await click(button('确认保存范围',loginRow));
      await scope.waitFor({state:'hidden',timeout:5000});
      await expand();
      assert.equal(await scope.inputValue(),'read');
      mode='lost-access';
      await scope.selectOption('none');
      await click(button('确认保存范围',loginRow));
      await verify.waitFor();
      mode='normal';
      await click(verify);
      await scope.waitFor({state:'hidden',timeout:5000});
      await expand();
      assert.equal(await scope.inputValue(),'none');
      await click(button('确认撤销本次登录',loginRow));
      await loginRow.waitFor({state:'detached',timeout:5000});
      await page.getByRole('heading',{name:'客户端授权'}).waitFor();
      assert.equal(new URL(page.url()).hash,'#clients');
      assert.deepEqual(posts,[['/access',303],['/access',303],['/revoke',303]]);
      console.log('PASS browser scope save, lost reply recheck and revoke without repeating a POST');
      await click(page.getByRole('link',{name:'安全',exact:true}));
      await click(button('退出网页'));
      await button('登录管理中心').waitFor();
      await page.goBack();
      assert.equal(await page.locator('article[data-pc]').count(),0);
      await context.close();
      console.log('PASS browser '+(mobile?'touch/dark':'keyboard/light')+' login, confirmation, clipboard, selection, logout/back');
    }
    assert.deepEqual(errors,[]);
    console.log('Screenshots:',path.basename(dir));
  } finally { await browser.close(); }
}
