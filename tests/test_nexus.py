import base64
import json
import os
import tempfile
import threading
import unittest
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPCookieProcessor, Request
from pathlib import Path
from unittest.mock import patch
from backend import server
from hub.bridge import Simulator, HomeAssistant, validate_server

class Client:
    def __init__(self, base):
        self.base=base
        self.opener=build_opener(HTTPCookieProcessor(CookieJar()))
    def call(self,path,body=None,method=None,token=None,origin=None):
        headers={}
        if body is not None:
            headers["Content-Type"]="application/json"
        if token:headers["Authorization"]="Bearer "+token
        if origin:headers["Origin"]=origin
        req=Request(self.base+path,data=None if body is None else json.dumps(body).encode(),headers=headers,method=method)
        try:response=self.opener.open(req,timeout=10)
        except HTTPError as e:response=e
        with response:return response.code,json.load(response)
    def register(self,email):
        return self.call("/api/auth/register",{"email":email,"display":"Test User","password":"test-password-123"})

class APIFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        cls.old_db,cls.old_port,cls.old_origin=server.DB,server.PORT,server.ORIGIN
        server.DB=Path(cls.tmp.name)/"test.db"
        server.init()
        cls.httpd=server.ThreadingHTTPServer(("127.0.0.1",0),server.Handler)
        server.PORT=cls.httpd.server_port
        cls.base=f"http://127.0.0.1:{server.PORT}"
        server.ORIGIN=cls.base
        cls.thread=threading.Thread(target=cls.httpd.serve_forever,daemon=True)
        cls.thread.start()
    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown();cls.httpd.server_close();cls.thread.join()
        server.DB,server.PORT,server.ORIGIN=cls.old_db,cls.old_port,cls.old_origin
        cls.tmp.cleanup()
    def test_demo_end_to_end(self):
        c=Client(self.base)
        self.assertEqual(c.call("/api/dashboard")[0],401)
        self.assertEqual(c.register("demo@example.test")[0],200)
        self.assertEqual(c.call("/api/devices",{"name":"Bruno","kind":"tv"})[0],409)
        self.assertEqual(c.call("/api/hub/demo",{})[0],200)
        photo="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jQZsAAAAASUVORK5CYII="
        status,r=c.call("/api/devices",{"name":"Bruno","kind":"tv","room":"Living room","photo":photo})
        self.assertEqual(status,201);device=r["id"]
        self.assertEqual(c.call("/api/devices",{"name":"  BRUNO  ","kind":"tv"})[0],409)
        self.assertEqual(c.call("/api/devices",{"name":"Bad","kind":"light","photo":"data:image/svg+xml;base64,aaaa"})[0],400)
        status,r=c.call("/api/commands",{"text":"Hey Nexus, turn Bruno on please."})
        self.assertEqual(status,200);self.assertEqual(r["status"],"done")
        status,r=c.call("/api/dashboard")
        self.assertEqual(r["devices"][0]["state"],"on");self.assertEqual(r["devices"][0]["photo"],photo)
        self.assertEqual(c.call("/api/commands",{"text":"Status of Bruno"})[1]["message"],"Bruno is on.")
        status,r=c.call("/api/commands",{"text":"Turn toaster on"})
        self.assertEqual(status,404);self.assertIn("no device named",r["error"])
        self.assertEqual(c.call("/api/commands",{"text":"Turn Bruno off"})[0],200)
        self.assertEqual(c.call("/api/devices/"+str(device),{"name":"Cinema"},method="PATCH")[0],200)
        self.assertEqual(c.call("/api/commands",{"text":"Turn on the Cinema"})[0],200)
        self.assertEqual(c.call("/api/commands",{"text":"Turn Bruno on"})[0],404)
        self.assertEqual(c.call("/api/device-control",{"id":device,"action":"off"})[0],200)
        self.assertEqual(c.call("/api/hub/disconnect",{})[0],409)
        self.assertEqual(c.call("/api/auth/logout",{})[0],200)
        self.assertEqual(c.call("/api/me")[0],401)
        self.assertEqual(c.call("/api/auth/login",{"email":"demo@example.test","password":"wrongpassword"})[0],401)
        self.assertEqual(c.call("/api/auth/login",{"email":"demo@example.test","password":"test-password-123"})[0],200)
        self.assertEqual(c.call("/api/dashboard")[1]["devices"][0]["name"],"Cinema")
        self.assertEqual(c.call("/api/devices/"+str(device),method="DELETE")[0],200)
        self.assertEqual(c.call("/api/hub/disconnect",{})[0],200)
    def test_bridge_end_to_end_and_isolation(self):
        a=Client(self.base);other=Client(self.base);hub=Client(self.base)
        self.assertEqual(a.register("bridge@example.test")[0],200);self.assertEqual(other.register("other@example.test")[0],200)
        status,result=a.call("/api/hub/pair-code",{});self.assertEqual(status,200)
        code=result["code"];status,claim=hub.call("/api/hub/claim",{"code":code,"engine":"simulator"})
        self.assertEqual(status,200);token=claim["token"]
        self.assertEqual(hub.call("/api/hub/claim",{"code":code})[0],404)
        self.assertEqual(hub.call("/api/hub/poll",{},token="invalid")[0],401)
        status,dev=a.call("/api/devices",{"name":"Bruno","kind":"tv","room":"Home","target":"living_room_tv"})
        self.assertEqual(status,201)
        self.assertEqual(a.call("/api/devices",{"name":"Other","kind":"tv","target":"living_room_tv"})[0],409)
        self.assertEqual(other.call("/api/device-control",{"id":dev["id"],"action":"on"})[0],404)
        self.assertEqual(other.call("/api/devices/"+str(dev["id"]),method="DELETE")[0],404)
        self.assertEqual(other.call("/api/dashboard")[1]["devices"],[])
        status,r=a.call("/api/commands",{"text":"Turn Bruno on"});self.assertEqual(status,200);self.assertEqual(r["status"],"queued")
        self.assertEqual(a.call("/api/dashboard")[1]["devices"][0]["state"],"unknown")
        status,poll=hub.call("/api/hub/poll",{},token=token)
        job=poll["command"];self.assertEqual(job["target"],"living_room_tv")
        adapter=Simulator({"living_room_tv":"unused"})
        state=adapter.apply(job["target"],job["action"])
        self.assertEqual(hub.call("/api/hub/ack",{"id":job["id"],"success":True,"state":state},token=token)[0],200)
        self.assertEqual(a.call("/api/dashboard")[1]["devices"][0]["state"],"on")
        self.assertEqual(hub.call("/api/hub/ack",{"id":job["id"],"success":True,"state":state},token=token)[0],409)
        self.assertEqual(a.call("/api/commands",{"text":"Turn Bruno off"})[0],200)
        job=hub.call("/api/hub/poll",{},token=token)[1]["command"]
        self.assertEqual(hub.call("/api/hub/ack",{"id":job["id"],"success":False,"message":"Appliance unreachable"},token=token)[0],200)
        self.assertEqual(a.call("/api/dashboard")[1]["devices"][0]["state"],"unknown")
        with server.db_connect() as db:db.execute("UPDATE hubs SET last_seen=0 WHERE mode='bridge'")
        self.assertEqual(a.call("/api/commands",{"text":"Turn Bruno on"})[0],409)
        self.assertEqual(a.call("/api/hub/disconnect",{},origin="https://other.example")[0],403)
    def test_expired_commands(self):
        c=Client(self.base);h=Client(self.base)
        c.register("expired@example.test")
        code=c.call("/api/hub/pair-code",{})[1]["code"]
        token=h.call("/api/hub/claim",{"code":code})[1]["token"]
        c.call("/api/devices",{"name":"TV","kind":"tv","target":"tv"})
        first=c.call("/api/commands",{"text":"Turn TV on"})[1]
        h.call("/api/hub/poll",{},token=token)
        with server.db_connect() as db:db.execute("UPDATE commands SET created=0 WHERE id=?",(first["id"],))
        response=c.call("/api/dashboard")[1]
        self.assertEqual(response["history"][0]["status"],"expired")
        self.assertEqual(response["devices"][0]["state"],"unknown")
        self.assertEqual(h.call("/api/hub/poll",{},token=token)[1]["command"],None)
    def test_bad_command(self):
        with self.assertRaises(server.APIError):server.parse_command("Play some music")

class HubTests(unittest.TestCase):
    def test_allowlist(self):
        with self.assertRaises(ValueError):Simulator({"tv":1}).apply("unknown","on")
        with self.assertRaises(ValueError):HomeAssistant("http://local","token",{"danger":"lock.front_door"})
        with self.assertRaises(ValueError):validate_server("http://example.com")
    def test_home_assistant_adapter_contract(self):
        with patch("hub.bridge.request",side_effect=[[],{"state":"playing"},[],{"state":"off"}]) as req:
            adapter=HomeAssistant("http://localhost:8123","token",{"tv":"media_player.tv"})
            self.assertEqual(adapter.apply("tv","on"),"on")
            self.assertEqual(adapter.apply("tv","off"),"off")
            self.assertEqual(req.call_args_list[0].args[1],"/api/services/media_player/turn_on")
            self.assertEqual(req.call_args_list[1].args[1],"/api/states/media_player.tv")
            with self.assertRaises(ValueError):adapter.apply("unknown","on")

if __name__=="__main__":unittest.main()
