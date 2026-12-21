"""Select a local Downloads/recordings directory through Android's real folder picker.

Use only on an authorized test phone/emulator. Does not grant storage access by shell.
"""
import argparse
from pathlib import Path
import re
import subprocess
import time
import xml.etree.ElementTree as ET

PACKAGE='org.ecghome.recorder.test'

def select_folder(adb: list[str], output: Path) -> None:
    output.mkdir(parents=True,exist_ok=True)
    def command(*args):
        return subprocess.check_output([*adb,*args],stderr=subprocess.STDOUT,timeout=30)
    def ui(name):
        remote=f'/data/local/tmp/ecg-folder-{time.monotonic_ns()}.xml'
        command('shell','uiautomator','dump',remote)
        content=command('exec-out','cat',remote)
        command('shell','rm',remote)
        (output/(name+'.xml')).write_bytes(content)
        return ET.fromstring(content)
    def find(tree,*,resource=None,text=None):
        return next((n for n in tree.iter('node') if (resource is None or n.get('resource-id','').endswith(resource)) and
            (text is None or n.get('text','').lower()==text.lower())),None)
    def tap(node):
        if node is None:raise RuntimeError('Expected folder-picker control missing')
        x,y,a,b=map(int,re.findall(r'\d+',node.get('bounds')))
        if a>x and b>y:
            command('shell','input','tap',str((x+a)//2),str((y+b)//2));return
        # API31 DocumentsUI can expose its bottom button with zero screen bounds.
        for attempt in range(20):
            command('shell','input','keyevent','KEYCODE_TAB')
            focused=find(ui('focus-'+str(attempt)),resource=node.get('resource-id'),text=node.get('text'))
            if focused is not None and focused.get('focused')=='true':
                command('shell','input','keyevent','KEYCODE_ENTER');return
        raise RuntimeError('Cannot focus folder-picker control')
    command('shell','input','keyevent','KEYCODE_WAKEUP');command('shell','wm','dismiss-keyguard')
    command('shell','mkdir','-p','/sdcard/Download/recordings')
    command('shell','am','start','-W','-f','0x10008000','-n',PACKAGE+'/org.ecghome.recorder.MainActivity')
    tree=ui('app')
    if find(tree,resource=':id/recording_location') is None:
        tap(find(tree,resource=':id/settings'));tree=ui('settings')
    location=find(tree,resource=':id/recording_location')
    if 'download/recordings' in location.get('text','').lower():
        tap(find(tree,resource=':id/apply_settings'));ui('already-selected');return
    tap(location);tree=ui('picker')
    choose=find(tree,resource=':id/action_menu_select')
    if choose is None:choose=find(tree,text='USE THIS FOLDER')
    if choose is None or choose.get('enabled')!='true':
        tap(find(tree,text='recordings'));tree=ui('inside-folder');choose=find(tree,resource=':id/action_menu_select')
    if choose is None:choose=find(tree,text='USE THIS FOLDER')
    if choose is None or choose.get('enabled')!='true':raise RuntimeError('Cannot select local recording folder')
    tap(choose);tree=ui('confirmation')
    allow=find(tree,resource='android:id/button1')
    if allow is not None:tap(allow);tree=ui('selected')
    location=find(tree,resource=':id/recording_location')
    if location is None or 'download/recordings' not in location.get('text','').lower():
        raise RuntimeError('Folder was not selected and persisted by the app')
    tap(find(tree,resource=':id/apply_settings'));ui('applied')

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial',required=True);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    root=Path(__file__).resolve().parents[1]
    select_folder([str(root/'.android-build/sdk/platform-tools/adb'),'-s',args.serial],args.output)
