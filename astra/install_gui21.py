"""One-time change requested by owner: check storage every five attacks."""
from pathlib import Path
import shutil
from farmbot_core import atomic_json, load_json


def migrate(root):
    root=Path(root)
    marker=root/'.gui21_storage_interval'
    if marker.exists():return False
    config_path=root/'config.json'
    config=load_json(config_path)
    changes=[(config_path,config,'storage_check_interval')]
    for instance in config['instances']:
        path=root/'farmbot_profiles'/instance['serial']/'profile.json'
        if path.exists():changes.append((path,load_json(path),'storage_interval'))
    for path,data,key in changes:
        if not isinstance(data,dict):raise ValueError('Invalid settings: '+str(path))
    for path,data,key in changes:
        backup=path.with_name(path.name+'.pre_gui21.bak')
        if not backup.exists():shutil.copy2(path,backup)
        data[key]=5
        atomic_json(path,data)
    marker.write_text('5\n',encoding='utf-8')
    return True

if __name__=='__main__':
    if migrate(Path(__file__).resolve().parent):print('Storage interval set to 5 for all configured accounts; existing settings backed up.')
    else:print('Storage interval migration already applied; saved user settings preserved.')
