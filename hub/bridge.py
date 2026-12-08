"""Nexus Hub agent: pair, poll authenticated jobs, allowlist targets, acknowledge states."""
import argparse
import getpass
import json
import os
import re
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse, quote
from urllib.request import Request, urlopen

class RemoteError(Exception):
    pass

def request(base, path, body=None, token=None, timeout=10):
    headers = {"Accept":"application/json"}
    if token:
        headers["Authorization"]="Bearer "+token
    if body is not None:
        headers["Content-Type"]="application/json"
    req=Request(base.rstrip("/")+path,data=None if body is None else json.dumps(body).encode(),headers=headers)
    try:
        with urlopen(req,timeout=timeout) as response:
            return json.load(response)
    except HTTPError as error:
        try:
            msg=json.load(error).get("error",f"HTTP {error.code}")
        except Exception:
            msg=f"HTTP {error.code}"
        raise RemoteError(msg) from error

def validate_server(url):
    parts=urlparse(url)
    if parts.scheme=="https" and parts.hostname:
        return
    if parts.scheme=="http" and parts.hostname in ("localhost","127.0.0.1","::1"):
        return
    raise ValueError("Nexus bridge requires HTTPS unless the server is on this same computer.")

class Simulator:
    def __init__(self, targets):
        self.states={key:"off" for key in targets}
    def apply(self, target, action):
        if target not in self.states or action not in ("on","off"):
            raise ValueError("The control target is not in the simulator allowlist.")
        self.states[target]=action
        return action

class HomeAssistant:
    """An explicitly configured allowlist; no arbitrary services, URLs or shell commands."""
    DOMAINS={"light","media_player","fan"}
    ACTIVE={"on","playing","paused","idle","buffering"}
    def __init__(self,url,token,targets):
        if urlparse(url).scheme not in ("http","https") or not token:
            raise ValueError("Configure a Home Assistant URL and a token in environment variables.")
        self.url,self.token,self.targets=url,token,targets
        for entity in targets.values():
            if not isinstance(entity,str) or not re.fullmatch(r"(light|media_player|fan)\.[a-z0-9_]+",entity):
                raise ValueError("Only explicit light, media_player and fan entities are supported.")
    def apply(self,target,action):
        entity=self.targets.get(target)
        if not entity or action not in ("on","off"):
            raise ValueError("The target is not in the Home Assistant allowlist.")
        domain=entity.split(".")[0]
        request(self.url,f"/api/services/{domain}/turn_{action}",{"entity_id":entity},self.token,timeout=10)
        end=time.monotonic()+10
        while time.monotonic()<end:
            observed=request(self.url,"/api/states/"+quote(entity,safe=""),None,self.token,timeout=5).get("state")
            if (action=="on" and observed in self.ACTIVE) or (action=="off" and observed=="off"):
                return action
            time.sleep(.7)
        raise ValueError("The appliance did not report the requested state.")

def read_config(path):
    with open(path,encoding="utf-8") as f:
        value=json.load(f)
    if not isinstance(value,dict) or not value or not all(isinstance(k,str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}",k) for k in value):
        raise ValueError("Target configuration must be a nonempty JSON object with valid keys.")
    return value

def save_token(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    # Protect the credential on Unix; keep the file private on Windows as well.
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w",encoding="utf-8") as f:
        json.dump(value,f)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server",default="http://localhost:8000")
    parser.add_argument("--token-file",default="hub/.nexus-token.json")
    sub=parser.add_subparsers(dest="sub",required=True)
    pair=sub.add_parser("pair");pair.add_argument("--engine",choices=["simulator","home-assistant"],default="simulator")
    pair.add_argument("--name",default="Nexus Hub")
    run=sub.add_parser("run");run.add_argument("--targets",default="hub/targets.example.json")
    args=parser.parse_args()
    validate_server(args.server)
    token_path=Path(args.token_file)
    if args.sub=="pair":
        if token_path.exists():
            raise SystemExit("Token file already exists. Use a different file for a new hub.")
        code=getpass.getpass("Enter pairing code from the Nexus app: ")
        result=request(args.server,"/api/hub/claim",{"code":code,"engine":args.engine,"name":args.name})
        save_token(token_path,{"server":args.server.rstrip("/"),"token":result["token"],"engine":args.engine})
        print("Paired successfully. Run the bridge to receive commands.")
        return
    config=json.loads(token_path.read_text(encoding="utf-8"))
    if config["server"]!=args.server.rstrip("/"):
        raise SystemExit("Server does not match the saved pairing credential.")
    targets=read_config(args.targets)
    engine=config["engine"]
    if engine=="simulator":
        adapter=Simulator(targets)
    elif engine=="home-assistant":
        adapter=HomeAssistant(os.environ.get("HA_URL",""),os.environ.get("HA_TOKEN",""),targets)
    else:
        raise SystemExit("Unknown configured bridge engine.")
    print("Nexus Hub online, engine:",engine,"· allowed targets:",", ".join(targets),flush=True)
    token=config["token"]
    while True:
        try:
            job=request(args.server,"/api/hub/poll",{},token)["command"]
            if job:
                try:
                    state=adapter.apply(job["target"],job["action"])
                    ack={"id":job["id"],"success":True,"state":state}
                    print(f"Command {job['id']} confirmed: {job['action']}",flush=True)
                except Exception as error:
                    ack={"id":job["id"],"success":False,"message":str(error)[:200]}
                    print(f"Command {job['id']} could not be confirmed.",flush=True)
                request(args.server,"/api/hub/ack",ack,token)
        except KeyboardInterrupt:
            break
        except Exception as error:
            print("Hub connection issue:",str(error),flush=True)
        time.sleep(1.5)

if __name__=="__main__":
    main()
