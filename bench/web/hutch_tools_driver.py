"""Hutch as an agent gets it with all its tools: one tool for each kind of work, in this process."""

import json
import re
import shutil
import tempfile

from tasks import count_cheap


class Driver:
    name = "hutch-tools"
    tools = "full"
    think = None

    async def start(self):
        import os
        self._home = tempfile.mkdtemp(prefix="hutch-bench-")
        os.environ["HUTCH_BASE_DIR"] = self._home
        os.environ.pop("DISPLAY", None)
        from mcp import types

        import hutch
        from hutch.mcp import INSTRUCTIONS, create_mcp_server
        self.version = hutch.__version__
        server = create_mcp_server(self.tools) if self.tools != "full" else create_mcp_server()
        self._types = types
        self._handlers = server.request_handlers
        tools = (await self._handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list"))).root.tools
        self.fixed = INSTRUCTIONS + json.dumps([t.model_dump(exclude_none=True) for t in tools])
        self._count = 0
        await self._create()

    async def _create(self):
        self.session = "bench"
        await self._tool("hutch_sessions", action="create", name="bench", headless=True)
        await self._tool("hutch_navigate", session="bench", url="about:blank")

    async def stop(self):
        await self._tool("hutch_sessions", action="close", name=self.session)
        shutil.rmtree(self._home, ignore_errors=True)

    async def _tool(self, tool, **arguments):
        request = self._types.CallToolRequest(
            method="tools/call", params=self._types.CallToolRequestParams(name=tool, arguments=arguments))
        result = (await self._handlers[self._types.CallToolRequest](request)).root
        return "\n".join(c.text for c in result.content if c.type == "text")

    async def _call(self, tool, **arguments):
        """A call the agent makes: what it writes and what it gets back both count."""
        await self._think()
        text = await self._tool(tool, session=self.session, **arguments)
        self.calls.append((json.dumps({"name": tool, "arguments": {"session": self.session, **arguments}}), text))
        self._learn(text)
        return text

    async def _think(self):
        if self.calls and self.think:
            await self.think()

    def _learn(self, text):
        for role, label, ref in re.findall(r'(?:^|[\s+])(?:- )?([a-z]+)(?: "((?:[^"\\]|\\.)*)")?[^\n]*?\[ref=(\w+)\]', text):
            self.seen[(role, label.replace('\\"', '"'))] = ref

    async def open(self, url):
        self.calls, self.seen, self.rows = [], {}, {}
        self.rows.update(count_cheap(await self._call("hutch_navigate", url=url)))

    def _ref(self, role, label):
        return self.seen.get((role, label))

    async def turn(self, steps, file):
        """One turn of the plan, in as few calls as Hutch's tools allow."""
        batch = []
        for action, *rest in steps:
            if action == "read":
                continue
            role, label, value = rest
            ref = self._ref(role, label) or (self._ref("textbox", label) if action == "date" else None)
            if ref is None and action not in ("scroll_to", "wait"):
                # not in what was shown: ask for the part of the page that has it
                await self._call("hutch_observe", selector=f'text="{label}"')
                ref = self._ref(role, label) or f'role={role}[name="{label}"]'
            if action in ("type", "date"):
                batch.append({"action": "fill", "selector": ref, "value": value})
            elif action in ("click", "hover"):
                batch.append({"action": action, "selector": ref})
            elif action == "select":
                batch.append({"action": "select", "selector": ref, "value": value})
            else:
                await self._flush(batch)
                await getattr(self, f"_{action}")(role, label, value, ref, file)
        await self._flush(batch)
        if ("read",) in steps:
            self.rows.update(count_cheap(self.calls[-1][1]))

    async def _flush(self, batch):
        if len(batch) == 1:
            await self._call("hutch_interact", **batch[0])
        elif batch:
            await self._call("hutch_interact", steps=list(batch))
        batch.clear()

    async def _accept(self, role, label, value, ref, file):
        await self._call("hutch_events", action="dialog", accept=True)
        await self._call("hutch_interact", action="click", selector=ref)

    async def _upload(self, role, label, value, ref, file):
        await self._call("hutch_interact", action="click", selector=ref)
        await self._call("hutch_events", action="files", files=[file])

    async def _drag(self, role, label, value, ref, file):
        target = self._ref("group", value)
        await self._call("hutch_call", command="drag_and_drop", args={"source": ref, "target": target})

    async def _scroll_to(self, role, label, value, ref, file):
        for _ in range(12):
            if self._ref(role, label):
                return
            await self._call("hutch_interact", steps=[{"action": "scroll", "amount": 3000}] * 4)

    async def _wait(self, role, label, value, ref, file):
        await self._call("hutch_navigate", action="wait_for", selector=f'text="{label}"', timeout=10000)

    def answer(self):
        return str(sum(self.rows.values()))
