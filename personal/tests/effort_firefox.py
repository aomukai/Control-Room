"""Opt-in browser exercise with a disposable host and no model calls."""
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
import time

from storage_firefox import firefox, launch


def exercise(command, url):
    def js(code):
        return command("ExecuteScript", script="const el=id=>document.getElementById(id);" + code,
                       args=[], newSandbox=True, sandbox="default", line=1, filename="effort-test.js")

    def wait(condition):
        for _ in range(100):
            if js("return " + condition):
                return
            time.sleep(.1)
        raise AssertionError(condition)

    command("Navigate", url=url)
    wait("!el('start-ai-form').hidden")
    js("el('setup-conversation-core').value='later'; el('personal-ai-name').value='Fixture'; "
       "el('start-ai-button').click()")
    wait("document.body.dataset.hasMind==='true'")
    js("el('btn-new-core').click()")
    wait("el('core-wizard-effort')?.closest('dialog').open")
    js("""
        document.querySelector(".core-wizard-skip").click();
        const set=(id,value,type="input")=>{
          el(id).value=value;
          el(id).dispatchEvent(new Event(type,{bubbles:true}));
        };
        set("core-wizard-endpoint","new:custom","change");
        set("core-wizard-cli","","change");
        set("core-wizard-baseurl","https://api.openai.com/v1");
        set("core-wizard-model","gpt-5");
        set("core-preset-name","Astra");
        set("core-wizard-key","synthetic-fixture");
    """)
    wait("Array.from(el('core-wizard-effort').options,o=>o.text).join(',')==='Runtime default,low,medium,high'")
    js("el('core-wizard-effort').value='low'; el('core-wizard-model').value='unknown';"
       "el('core-wizard-model').dispatchEvent(new Event('input')); el('core-preset-save').click()")
    wait("el('core-wizard-effort').selectedOptions[0]?.disabled && "
         "document.querySelector('.core-settings-dialog [role=alert]').textContent.includes('supported reasoning')")
    js("el('core-wizard-model').value='gpt-5';el('core-wizard-model').dispatchEvent(new Event('input'));"
       "el('core-preset-save').click()")
    wait("el('agent-list').textContent.includes('Astra') && el('agent-list').textContent.includes('low')")
    command("Refresh")
    wait("el('agent-list')?.textContent.includes('low')")
    # An editable card shows its effort and stays changeable; only a sealed card freezes it.
    js("el('btn-new-core').click();document.querySelector('.core-wizard-skip').click();"
       "const edit=el('core-preset-edit'); edit.selectedIndex=1; edit.dispatchEvent(new Event('change'))")
    wait("!el('core-wizard-effort').disabled && el('core-wizard-effort').value==='low'")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as folder, ExitStack() as resources:
        base = Path(folder).resolve()
        host = launch(resources, base, [sys.executable, str(Path(__file__).resolve().parents[1] / "host.py"),
                                       "--port", "0", "--data-root", str(base / "data")])
        exercise(firefox(resources, base), host.stdout.readline().strip().split()[-1])
        print("Firefox effort smoke test passed")
