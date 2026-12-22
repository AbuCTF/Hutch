"""Hutch as an agent gets it with ``HUTCH_TOOLS=lean``: steps written one a line, through hutch_do."""

import json

import hutch_tools_driver
from tasks import count_cheap


def q(text):
    return json.dumps(text, ensure_ascii=False)


class Driver(hutch_tools_driver.Driver):
    name = "hutch"
    tools = "lean"

    async def _create(self):
        self.session = "agent"
        self.calls = []
        await self._do("open about:blank")

    async def open(self, url):
        self.calls, self.seen, self.rows = [], {}, {}
        self.rows.update(count_cheap(await self._do(f"open {url}")))

    async def _do(self, steps):
        request = self._types.CallToolRequest(
            method="tools/call", params=self._types.CallToolRequestParams(name="hutch_do", arguments={"steps": steps}))
        result = (await self._handlers[self._types.CallToolRequest](request)).root
        text = "\n".join(c.text for c in result.content if c.type == "text")
        self.calls.append((json.dumps({"name": "hutch_do", "arguments": {"steps": steps}}, ensure_ascii=False), text))
        return text

    async def turn(self, steps, file):
        lines = []
        for action, *rest in steps:
            if action == "read":
                continue
            role, label, value = rest
            if action in ("click", "hover"):
                lines.append(f"{action} {q(label)}")
            elif action in ("type", "date"):
                lines.append(f"type {q(label)} {q(value)}")
            elif action == "select":
                lines.append(f"select {q(label)} {q(value)}")
            elif action == "accept":
                lines += ["dialog accept", f"click {q(label)}"]
            elif action == "upload":
                lines.append(f"upload {q(label)} {q(file)}")
            elif action == "drag":
                lines.append(f"drag {q(label)} to {q(value)}")
            elif action == "wait":
                lines[-1] += f" => {q(label)}"
            elif action == "scroll_to":
                lines.append(f"scroll until {q(label)}")
        if lines:
            await self._think()
            await self._do("\n".join(lines))
        if ("read",) in steps:
            self.rows.update(count_cheap(self.calls[-1][1]))
