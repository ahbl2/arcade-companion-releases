# LY provenance and modification notice (Arcade Control Assistant, 2026-11-30).
# Credits: haven80 and contributors, sukualam and contributors, and Lexonight1
# and the TRCC Linux contributors. See DEPLOYMENT.md for pinned source and
# LICENSE-TRANSPORT-GPL3.txt for the GNU GPL version 3 text.
# Arcade implements LY-only framing and model validation, Pillow JPEG encoding,
# injected I/O, and a separate PNG preview. Later changes cover the wire canvas,
# cancellation and packet reuse.
"""Display transport boundary; LY protocol prototype, no direct hardware access.
Protocol facts from trofeo-lcd-rs f9d40ca and thermalright-trcc-linux 6e25803.
GPL-3.0-or-later for this protocol module; see research notes.
"""
import io,struct,os,tempfile
from pathlib import Path
from PIL import Image
SIZE=(1920,400)
# Same-model PM 69 / SUB 2 JPEG canvas from pinned TRCC geometry.
WIRE_SIZE = (1920, 440)
LY_MODEL = (69, 2)

def jpeg(image, *, size=SIZE):
    if image.size!=size: raise ValueError('wrong dimensions')
    for q in (90,78,66,54,42,30,20):
        out=io.BytesIO();image.convert('RGB').save(out,'JPEG',quality=q,subsampling=0)
        if len(out.getvalue())<450000:return out.getvalue()
    raise ValueError('frame too large')
def packetize(payload):
    if not 0<len(payload)<450000:raise ValueError('invalid payload length')
    count=len(payload)//496+1
    buf=bytearray(((count+3)//4)*4*512)
    for i in range(count):
        piece=payload[i*496:(i+1)*496]
        struct.pack_into('<BBIHBHH',buf,i*512,1,255,len(payload),len(piece),1,count,i)
        buf[i*512+16:i*512+16+len(piece)]=piece
    return bytes(buf)
def handshake_model(reply):
    if len(reply)<37 or (reply[0],reply[1],reply[8])!=(3,255,1):raise ValueError('invalid handshake')
    return 64+max(1,reply[20] if reply[20]>3 else 1),reply[22]+1
class LY:
    """Injected bulk link; real USBLink is optional and explicitly enabled."""
    def __init__(self, link, *, size=SIZE, reuse_packets=False):
        self.link = link
        self.ready = False
        self.size = size
        self.reuse_packets = reuse_packets
        self._encoded = (None, None)
    def open(self):
        self.ready=False
        try:
            if hasattr(self.link,'open'):self.link.open()
            self.link.write(bytes([2,255,0,0,0,0,0,0,1])+bytes(2039),1000)
            model = handshake_model(self.link.read(512,1000))
            if model != LY_MODEL:
                raise ValueError(f'unexpected panel fingerprint {model}; expected {LY_MODEL}')
            self.ready=True
            return model
        except Exception:
            self.close()
            raise
    def present(self):
        return self.ready and (not hasattr(self.link,"present") or self.link.present())
    def close(self):
        self.ready=False
        if hasattr(self.link,'close'):self.link.close()
    def send(self,image, *, stopping=lambda: False, write_timeout=5000):
        if not self.ready:raise OSError('not initialized')
        try:
            previous, data = self._encoded
            if image is not previous:
                data = packetize(jpeg(image,size=self.size))
                if self.reuse_packets:
                    self._encoded = (image, data)
            for i in range(0,len(data),4096):
                if stopping():raise InterruptedError("LCD output stopping")
                self.link.write(data[i:i+4096],write_timeout)
            if stopping():raise InterruptedError("LCD output stopping")
            if not self.link.read(512,1000):raise OSError('missing acknowledgement')
        except Exception:self.close();raise
class PNG:
    def __init__(self,path):self.path=Path(path)
    def open(self):self.path.parent.mkdir(parents=True,exist_ok=True)
    def send(self,image):
        if image.size!=SIZE:raise ValueError('wrong dimensions')
        with tempfile.NamedTemporaryFile(dir=self.path.parent,suffix='.png',delete=False) as f:name=f.name
        try:image.save(name,'PNG');os.replace(name,self.path)
        finally:
            if os.path.exists(name):os.unlink(name)
