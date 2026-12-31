import os
from pathlib import Path
import subprocess
from portula import win32

ops = win32.get_ops()
print('USER SID', ops.current_user_sid(), flush=True)
local = Path(ops.known_folder('LOCALAPPDATA'))
print('KNOWN LOCALAPPDATA', local, flush=True)
paths = [Path('D:/'), *reversed(local.parents), local]
for path in paths:
    print('\nPATH', path, flush=True)
    try:
        print('PORTULA SECURITY', repr(ops.security(path)), flush=True)
        win32.check_scratch_ancestors([path], ops=ops)
        print('PORTULA INDIVIDUAL CHECK: accepted', flush=True)
    except Exception as exc:
        print('PORTULA CHECK ERROR', repr(exc), flush=True)
    subprocess.run(['icacls', str(path)], check=False)
