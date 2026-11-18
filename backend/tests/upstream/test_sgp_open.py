import asyncio,sys,time,types,ast
from pathlib import Path
import weakref
source=Path(sys.argv[1]).read_text()
tree=ast.parse(source)
helper=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='_ensure_slip_open')
ns={'asyncio':asyncio,'_SLIP_OPEN_STATE':weakref.WeakKeyDictionary()}
exec(ast.get_source_segment(source,helper),ns)
ensure=ns['_ensure_slip_open']
class Element:
 def __init__(self,page,visible=True): self.page=page;self.visible=visible
 async def is_visible(self):return self.visible
 async def get_attribute(self,name):return getattr(self.page,"aria",None)
 async def click(self,timeout):
  self.page.clicks+=1;self.page.expanded=not self.page.expanded;self.page.ready=time.monotonic()+self.page.delay
class Empty:
 def filter(self,**kw):return self
 async def element_handles(self):return []
class Page:
 def __init__(self,delay=0,opened=False,control=True):
  self.delay=delay;self.expanded=opened;self.control=control;self.ready=0;self.clicks=0;self.el=Element(self)
 async def evaluate(self,s):return self.expanded and time.monotonic()>=self.ready
 async def query_selector_all(self,s):return [Element(self,False),self.el] if self.control else []
 def locator(self,s):return Empty()
 async def wait_for_timeout(self,n):await asyncio.sleep(n/1000)
async def main():
 p=Page(delay=1.8); assert await ensure(p,poll_timeout_s=3); assert p.clicks==1; print('PASS slow expansion >1.5s one click')
 assert await ensure(p);assert p.clicks==1;print('PASS already open never toggled')
 p.expanded=False;assert await ensure(p,poll_timeout_s=3);assert p.clicks==2;print('PASS next selection minimizes again and reopens')
 p=Page(delay=1.8);assert not await ensure(p,poll_timeout_s=.4);assert not await ensure(p,poll_timeout_s=.4);assert p.clicks==1;assert await ensure(p,poll_timeout_s=2);assert p.clicks==1;print('PASS pending latch across calls')
 p=Page(delay=.2);a,b=await asyncio.gather(ensure(p),ensure(p));assert a and b and p.clicks==1;print('PASS concurrent callers serialize one click')
 p=Page(delay=100);assert not await ensure(p,poll_timeout_s=.4);assert not await ensure(p,poll_timeout_s=.4);assert p.clicks==1;print('PASS failed hydration remains unreadable without repeated clicks')
 p=Page();p.aria="true";assert not await ensure(p,poll_timeout_s=.4);assert p.clicks==0;print("PASS aria-expanded true waits without click")
 p=Page(control=False);assert not await ensure(p);assert p.clicks==0;print('PASS absent control fails closed')
asyncio.run(main())
