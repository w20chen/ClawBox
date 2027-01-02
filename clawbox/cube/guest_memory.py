"""Guest negotiation for the optional zero-target page-reporting device."""
from __future__ import annotations

import json
import shlex


def verify_free_page_reporting(sandbox, *, rescan_if_missing: bool = False) -> dict:
    # Direct-kernel ARM templates use Device Tree rather than ACPI. Their guest
    # must scan PCI once after the VMM adds the device. This runs only at create;
    # subsequent snapshots retain the negotiated device and guest driver state.
    code = """import json,pathlib,time,sys
def devices():
 result=[]
 for p in pathlib.Path('/sys/bus/virtio/devices').glob('*'):
  if int((p/'device').read_text().strip(),16)==5:
   result.append(dict(path=str(p),driver=(p/'driver').resolve().name,features=(p/'features').read_text().strip()))
 return result
found=devices()
rescanned=False
if not found and RESCAN:
 pathlib.Path('/sys/bus/pci/rescan').write_text('1\\n')
 rescanned=True
deadline=time.monotonic()+5
while True:
 found=devices()
 ready=len(found)==1 and found[0]['driver']=='virtio_balloon' and found[0]['features'][5:6]=='1'
 if ready or time.monotonic()>=deadline:
  print(json.dumps(dict(negotiated=ready,pci_rescanned=rescanned,devices=found)));sys.exit(0 if ready else 1)
 time.sleep(.1)
""".replace('RESCAN', repr(rescan_if_missing))
    result = sandbox.commands.run('python3 -c ' + shlex.quote(code), timeout=15)
    if result.exit_code:
        raise RuntimeError('guest did not negotiate free-page reporting: '
                           + (result.stdout + result.stderr)[-2000:])
    evidence = json.loads(result.stdout)
    if evidence.get('negotiated') is not True:
        raise RuntimeError('guest free-page reporting evidence is incomplete')
    return evidence
