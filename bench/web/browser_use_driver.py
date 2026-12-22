"""browser-use as its own agent gets it: the Python REPL with the ultrafast ``bu`` helpers, in a fresh local Chrome."""

import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from tasks import count_cheap

os.environ.update(ANONYMIZED_TELEMETRY="false", BROWSER_USE_AUTO_LOGIN="false")


class Driver:
    name = "browser-use"
    think = None

    async def start(self):
        import importlib.metadata

        from browser_use import Browser
        from browser_use.agent.loop import python
        from browser_use.agent.prompt import LOCAL_PROMPT, SYSTEM_PROMPT
        from browser_use.ax import AX_PROMPT
        from browser_use.repl import Repl
        self.version = importlib.metadata.version("browser-use")
        self._home = tempfile.mkdtemp(prefix="bu-bench-")
        self._browser = Browser("chromium", headless=True, executable_path=shutil.which("google-chrome"))
        env = await self._browser.start()
        self._repl = Repl(Path(self._home), env, mode="ultrafast")
        self.fixed = SYSTEM_PROMPT + AX_PROMPT + LOCAL_PROMPT + json.dumps(
            {"name": "python", "description": python.__doc__, "parameters": {"code": "string"}})

    async def stop(self):
        await self._repl.close()
        await self._browser.stop()
        shutil.rmtree(self._home, ignore_errors=True)

    async def _cell(self, code):
        if self.calls and self.think:
            await self.think()
        result = await self._repl.call("exec", code, 60)
        text = result["output"] + (f"\nError: {result['error']}" if result["error"] else "")
        self.calls.append((json.dumps({"name": "python", "arguments": {"code": code}}), text))
        for ref, role, label in re.findall(r'^\*?\[(\d+)\] ([\w-]+)(?: "([^"]*)")?', text, re.M):
            self.seen[(role, label)] = ref
        return text

    async def open(self, url):
        self.calls, self.seen, self.rows = [], {}, {}
        # tabs an earlier task left open would only confuse this one
        await self._repl.call("exec", "for t in list_tabs()[1:]: cdp('Target.closeTarget', targetId=t['targetId'])\n"
                                      "switch_tab(list_tabs()[0])", 60)
        self.rows.update(count_cheap(await self._cell(f"goto_url({url!r}); bu.state()")))

    def _id(self, role, label):
        names = {"combobox": ("select", "combobox"), "": ("textbox", "Date", "DateTime")}.get(role, (role,))
        for (shown, name), ref in self.seen.items():
            if name == label and (shown in names or role == ""):
                return ref

    async def turn(self, steps, file):
        code = []
        wanted = [(role, label) for action, role, label, _ in (s for s in steps if s != ("read",))
                  if action in ("click", "type")]
        if wanted and not any(self._id(*w) for w in wanted):
            # nothing of it was in the last state: look again, then at a tab that may have opened
            await self._cell("bu.state()")
            if not any(self._id(*w) for w in wanted) and "no change" in self.calls[-2][1]:
                await self._cell("tabs = list_tabs(); print(tabs); here = js('location.href')\n"
                                 "switch_tab(next(t for t in tabs if t['url'] != here)); bu.state()")
        for action, *rest in steps:
            if action == "read":
                continue
            role, label, value = rest
            ref = self._id(role, label)
            if ref is None and action in ("click", "type"):
                # not in the state: the prompt says to filter the accessibility tree in Python
                code.append(f"n = next(n['backendDOMNodeId'] for n in cdp('Accessibility.getFullAXTree')['nodes'] "
                            f"if n.get('role', {{}}).get('value') == {role!r} and n.get('name', {{}}).get('value') == {label!r})")
                ref = "n"
            if action in ("type", "date", "select"):
                code.append(f"bu.type({ref}, {value!r})")
            elif action in ("click", "accept"):
                code.append(f"bu.click({ref})")
            elif action == "upload":
                field = next((i for (role, _), i in self.seen.items() if role == "file"), None)
                code.append(f"cdp('DOM.setFileInputFiles', backendNodeId={field}, files=[{file!r}])")
            elif action == "hover":
                code.append(f"q = cdp('DOM.getBoxModel', backendNodeId={ref})['model']['content']\n"
                            "cdp('Input.dispatchMouseEvent', type='mouseMoved', x=sum(q[0::2])/4, y=sum(q[1::2])/4)\nbu.state()")
            elif action == "wait":
                code.append(f"import time\nfor _ in range(40):\n    if js({f'document.body.innerText.includes({json.dumps(label)})'!r}): break\n"
                            "    time.sleep(0.25)\nbu.state()")
            elif action == "scroll_to":
                code.append(f"import time\nfor _ in range(40):\n    if js({f'document.body.innerText.includes({json.dumps(label)})'!r}): break\n"
                            "    js('scrollTo(0, document.body.scrollHeight)'); time.sleep(0.25)\n"
                            f"print([(n['backendDOMNodeId'], n['name']['value']) for n in cdp('Accessibility.getFullAXTree')['nodes'] "
                            f"if n.get('role', {{}}).get('value') == {role!r} and n.get('name', {{}}).get('value') == {label!r}])")
            elif action == "drag":
                code.append(f"q = cdp('DOM.getBoxModel', backendNodeId={ref})['model']['content']\n"
                            f"x, y = sum(q[0::2])/4, sum(q[1::2])/4\n"
                            f"t = js(\"(()=>{{const r=[...document.querySelectorAll('h2')].find(h=>h.textContent=={value!r}).parentElement"
                            ".getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()\")\n"
                            "cdp('Input.dispatchMouseEvent', type='mousePressed', x=x, y=y, button='left', clickCount=1)\n"
                            "for i in range(1, 6): cdp('Input.dispatchMouseEvent', type='mouseMoved', x=x+(t[0]-x)*i/5, y=y+(t[1]-y)*i/5, button='left', buttons=1)\n"
                            "cdp('Input.dispatchMouseEvent', type='mouseReleased', x=t[0], y=t[1], button='left', clickCount=1)\nbu.state()")
        if code:
            text = await self._cell("\n".join(code))
            if "StopIteration" in text:
                await self._in_frame(steps)
            found = re.search(r"\[\((\d+), '([^']*)'\)\]", text)
            if found:
                self.seen[("button", found[2])] = found[1]
        if ("read",) in steps:
            self.rows.update(count_cheap(self.calls[-1][1]))

    async def _in_frame(self, steps):
        """Nothing in the page's own tree: the control is in another site's frame, which the prompt reaches with js()."""
        code = ["t = iframe_target('frame2')"]
        for action, role, label, value in steps:
            if action == "type":
                code.append(f"js({f'''(()=>{{const e=[...document.querySelectorAll('label')].find(l=>l.textContent.includes({json.dumps(label)})).querySelector('input');e.value={json.dumps(value)};e.dispatchEvent(new Event('input',{{bubbles:true}}))}})()'''!r}, target_id=t)")
            else:
                code.append(f"js({f'''[...document.querySelectorAll('button')].find(b=>b.textContent=={json.dumps(label)}).click()'''!r}, target_id=t)")
        code.append("wait_for_network_idle(); print(js('document.body.innerText', target_id=t))")
        await self._cell("\n".join(code))

    def answer(self):
        return str(sum(self.rows.values()))
