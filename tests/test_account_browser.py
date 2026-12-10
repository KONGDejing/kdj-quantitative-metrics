"""Real Chrome smoke test with two isolated browser contexts and fake accounts."""
from __future__ import annotations

from datetime import date, timedelta
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

import requests
import uvicorn

from src.api import app
from src import accounts
from src.trading_calendar import calendar_status
from tests.test_accounts import AccountFixture


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(shutil.which("google-chrome") and shutil.which("node"), "Chrome and Node required")
class AccountBrowserTests(AccountFixture):
    def test_two_browser_sessions_can_login_edit_rules_and_record_only_own_trade(self):
        self.add_stock("alice", "600498", "烽火通信")
        self.add_stock("bob", "002179", "中航光电")
        accounts.update_account("alice", name="弟弟（烽火通信）")
        web_port, chrome_port = free_port(), free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=web_port, lifespan="off", log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        chrome = None
        session = requests.Session()
        session.trust_env = False
        periods = {"periods": [{"label": "近1年", "start_date": "2025-12-02"}],
                   "earliest_date": "2020-01-01", "latest_date": "2026-12-02"}
        trade_day = date.today()
        while calendar_status(trade_day)["verified"] and not calendar_status(trade_day)["is_session"]:
            trade_day -= timedelta(days=1)
        try:
            with patch("src.band_analysis.available_periods", return_value=periods):
                thread.start()
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(0.05)
                self.assertTrue(server.started)
                chrome = subprocess.Popen([
                    shutil.which("google-chrome"), "--headless", "--no-sandbox", "--disable-gpu",
                    "--disable-background-networking", "--no-first-run", "--no-default-browser-check",
                    f"--remote-debugging-port={chrome_port}", f"--user-data-dir={self.root / 'chrome'}", "about:blank",
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                debug = None
                for _ in range(100):
                    try:
                        debug = session.get(f"http://127.0.0.1:{chrome_port}/json/version", timeout=0.2).json()
                        break
                    except requests.RequestException:
                        time.sleep(0.1)
                self.assertIsNotNone(debug)
                script = r'''
const assert = require('assert/strict');
const ws = new WebSocket(process.env.CDP_URL);
let seq = 0; const pending = new Map();
ws.onmessage = event => {const m=JSON.parse(event.data); const p=pending.get(m.id); if(p){pending.delete(m.id); clearTimeout(p.timer); m.error?p.reject(new Error(JSON.stringify(m.error))):p.resolve(m.result);}};
function call(method, params={}, sessionId) {return new Promise((resolve,reject)=>{const id=++seq; const timer=setTimeout(()=>reject(new Error('CDP timeout '+method)),10000);pending.set(id,{resolve,reject,timer});ws.send(JSON.stringify({id,method,params,sessionId}));});}
async function evaluate(sessionId, expression) {const r=await call('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true},sessionId);if(r.exceptionDetails) throw new Error(r.exceptionDetails.text+' '+r.exceptionDetails.exception?.description);return r.result?.value;}
async function until(sessionId, expression) {for(let i=0;i<100;i++){try{if(await evaluate(sessionId,expression))return;}catch(_){}await new Promise(r=>setTimeout(r,100));}throw new Error('UI wait timed out: '+expression);}
async function page() {const {browserContextId}=await call('Target.createBrowserContext');const {targetId}=await call('Target.createTarget',{url:process.env.WEB_URL,browserContextId});const {sessionId}=await call('Target.attachToTarget',{targetId,flatten:true});await until(sessionId,"document.getElementById('account-login') && !document.getElementById('account-login').hidden");return sessionId;}
async function login(s,id,key,name=id) {
  await evaluate(s,`document.getElementById('login-account').value=${JSON.stringify(name)};document.getElementById('login-key').value=${JSON.stringify(key)};document.getElementById('login-key').focus();`);
  await call('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter',windowsVirtualKeyCode:13,text:'\r'},s);
  await call('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter',windowsVirtualKeyCode:13},s);
  await until(s,`document.getElementById('account-label')?.textContent.includes('(${id})') && !document.body.classList.contains('auth-locked')`);
}
(async()=>{
  await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject;});
  const a=await page(), b=await page();
  await login(a,'alice',process.env.ALICE_KEY,'弟弟（烽火通信）');await login(b,'bob',process.env.BOB_KEY);
  assert.equal(await evaluate(a,"document.getElementById('account-label').textContent.includes('弟弟（烽火通信）')"),true);
  await until(a,"document.getElementById('symbols').textContent.includes('600498')");
  await until(b,"document.getElementById('symbols').textContent.includes('002179')");
  assert.equal(await evaluate(a,"document.getElementById('symbols').textContent.includes('002179')"),false);
  assert.equal(await evaluate(b,"document.getElementById('symbols').textContent.includes('600498')"),false);
  assert.equal(await evaluate(a,"document.getElementById('account-admin').hidden"),true);
  assert.equal(await evaluate(a,"document.getElementById('trade-submit').disabled"),false);
  await until(a,"loadedAccountRule?.code === '600498'");
  await evaluate(a,"document.getElementById('rule-mode').value='manual';document.getElementById('rule-k-low').value='12';document.getElementById('rule-stop').value='9';saveAccountRule()");
  assert.equal(await evaluate(a,"(async()=> (await requestJson('/api/account/rules/600498')).kdj_lower)()"),12);
  await evaluate(a,`window.confirm = text => {window.tradePreviewText=text; return false;};document.getElementById('trade-date').value=${JSON.stringify(process.env.TRADE_DAY)};document.getElementById('trade-code').value='600498';document.getElementById('trade-side').value='buy';document.getElementById('trade-lots').value='1';document.getElementById('trade-price').value='10';document.getElementById('trade-stop-loss').value='9';document.getElementById('trade-submit').click();`);
  await until(a,"document.getElementById('trade-status').textContent.includes('已取消')");
  assert.equal(await evaluate(a,"window.tradePreviewText.includes('持仓 1 手')"),true);
  assert.equal(await evaluate(a,"(async()=> (await requestJson('/api/trade-ledger?symbol=600498')).ledgers['600498'].total_lots)()"),0);
  await evaluate(a,"window.confirm = () => true; document.getElementById('trade-submit').click();");
  await until(a,"document.getElementById('trade-status').textContent.includes('已记录')");
  assert.equal(await evaluate(a,"(async()=> (await requestJson('/api/trade-ledger?symbol=600498')).ledgers['600498'].total_lots)()"),1);
  assert.equal(await evaluate(b,"(async()=> Object.keys((await requestJson('/api/trade-ledger')).ledgers).length)()"),0);
  await evaluate(a,"void logoutAccount()");
  await until(a,"document.body.classList.contains('auth-locked')");
  assert.equal(await evaluate(b,"(async()=> (await requestJson('/api/status')).account.id)()"),'bob');
  console.log('browser: two logins, isolated stocks/rules/trades, logout: PASS');
})().then(()=>ws.close()).catch(e=>{console.error(e.message);ws.close();process.exitCode=1;});
'''
                result = subprocess.run(["node", "-e", script], env={**os.environ,
                    "CDP_URL": debug["webSocketDebuggerUrl"], "WEB_URL": f"http://127.0.0.1:{web_port}/",
                    "ALICE_KEY": self.credentials["alice"], "BOB_KEY": self.credentials["bob"], "TRADE_DAY": trade_day.isoformat()},
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        finally:
            if chrome is not None:
                chrome.terminate()
                try:
                    chrome.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    chrome.kill()
                    chrome.wait(timeout=5)
            server.should_exit = True
            thread.join(timeout=5)
