from pathlib import Path
import tempfile
import unittest

from channel_sync.app import handle
from channel_sync.maxapi import DeliveryError

MESSAGE = {"message_id":1,"chat":{"type":"channel","id":-1001},"caption":"Важное видео",
           "video":{"file_id":"fixture","file_name":"source.mp4","file_size":8}}

class Sink:
    def __init__(self):
        self.calls=[]
    def finish(self,*args,**kwargs):
        self.calls.append((args,kwargs))

class FakeTelegram:
    max_bytes=1024
    def download(self,file_id,dest):
        assert file_id == "fixture"
        dest.write_bytes(b"fixture!")

class FakeMax:
    def __init__(self, fail=None):
        self.fail=fail
        self.uploads=0
        self.edits=[]
    def check_channel(self):
        pass
    def check_post(self,mid):
        assert mid=="old"
    def upload(self,kind,path):
        self.uploads+=1
        assert kind=="video"
        assert path.read_bytes()==b"fixture!"
        return {"type":"video","payload":{"token":"fake-attachment"}}
    def publish(self,html,attachments):
        assert len(attachments)==1
        if self.fail:
            raise self.fail
        return "fake-post"
    def edit(self,mid,html,attachments):
        self.edits.append(mid)
        return mid

class DeliveryTests(unittest.TestCase):
    def job(self,target="max",remote=None):
        return {"id":1,"target":target,"key":"fake:1","revision":1,"messages":[MESSAGE],"remote_id":remote,"attempts":1}

    def test_unknown_create_not_retried(self):
        with tempfile.TemporaryDirectory() as d:
            sink=Sink()
            handle(sink,self.job(),FakeTelegram(),FakeMax(DeliveryError("unknown","uncertain")),Path(d),8)
            self.assertEqual(sink.calls[0][0],(1,"unknown"))

    def test_known_retry_reuses_uploaded_asset(self):
        with tempfile.TemporaryDirectory() as d:
            sink=Sink()
            m=FakeMax(DeliveryError("retry","processing",1))
            handle(sink,self.job(),FakeTelegram(),m,Path(d),8)
            m.fail=None
            handle(sink,self.job(),FakeTelegram(),m,Path(d),8)
            self.assertEqual([x[0][1] for x in sink.calls],["pending","published"])
            self.assertEqual(m.uploads,1)

    def test_edit_uses_existing_remote_id(self):
        with tempfile.TemporaryDirectory() as d:
            sink,m=Sink(),FakeMax()
            handle(sink,self.job(remote="old"),FakeTelegram(),m,Path(d),8)
            self.assertEqual(m.edits,["old"])
            self.assertEqual(sink.calls[0][1]["remote_id"],"old")

    def test_packaging_does_not_invoke_provider(self):
        with tempfile.TemporaryDirectory() as d:
            for i,target in enumerate(("vk","rutube"),1):
                sink=Sink()
                j=self.job(target)
                j["id"]=i
                handle(sink,j,FakeTelegram(),None,Path(d),8)
                self.assertEqual(sink.calls, [((i,"manual"),{})])
                exports=list((Path(d)/"export"/target).glob("*/metadata.json"))
                self.assertEqual(len(exports),1)
