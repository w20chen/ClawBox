//! Private incremental restore. Original templates use the existing mapping path.
use std::ffi::{CStr,CString};
use std::fs::{self,File};
use std::io::{self, BufWriter, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::io::AsRawFd;
use std::path::{Path,PathBuf};
use serde::{Deserialize,Serialize};
#[derive(Deserialize)]
struct Config { library: PathBuf, registry: PathBuf }
#[derive(Deserialize)]
struct Descriptor { container: PathBuf, logical_bytes: u64 }
#[derive(Serialize)]
struct Mapping { source: PathBuf, hva: u64, offset: u64, length: u64 }

fn write_mappings(file: impl Write, mappings: &[Mapping]) -> io::Result<()> {
    // serde_json emits many short writes per mapping. Flush explicitly so
    // even an error in the last buffer prevents publication and pager start.
    let mut writer = BufWriter::new(file);
    serde_json::to_writer(&mut writer, mappings).map_err(|e| invalid(e.to_string()))?;
    writer.flush()
}
type Handle=*mut libc::c_void;
type Open=unsafe extern "C" fn(*const libc::c_char)->Handle;
type Close=unsafe extern "C" fn(Handle);
type Size=unsafe extern "C" fn(Handle)->u64;
type Map=unsafe extern "C" fn(Handle,Handle,Handle,u64,u64)->i32;
type Prefetch=unsafe extern "C" fn(Handle,Handle,u64)->i32;
type Start=unsafe extern "C" fn(Handle)->i32;
type Discard=unsafe extern "C" fn(Handle,Handle,u64)->i32;
type Error=unsafe extern "C" fn()->*const libc::c_char;
pub struct Restore {
    library: Handle, pager: Handle, registry: PathBuf,
    objects: Vec<(Handle,Option<File>,PathBuf)>, mappings: Vec<Mapping>,
    open: Open, open_raw: Open, close: Close, size: Size, map: Map, prefetch: Prefetch,
    start: Start, pager_close: Close, error: Error,
}
unsafe impl Send for Restore {}
unsafe impl Sync for Restore {}
fn invalid(message:impl Into<String>)->io::Error {
    io::Error::new(io::ErrorKind::Other,format!("CLAWBOX_IDLE_SNAPSHOT_V2: {}",message.into()))
}
fn cpath(path:&Path)->io::Result<CString> {
    CString::new(path.as_os_str().as_bytes()).map_err(|_|invalid("NUL in path"))
}
unsafe fn symbol<T:Copy>(library:Handle,name:&[u8])->io::Result<T> {
    let address=libc::dlsym(library,name.as_ptr() as _);
    if address.is_null(){return Err(invalid(format!("missing native symbol {:?}",name)));}
    Ok(std::mem::transmute_copy(&address))
}
impl Restore {
    pub fn load()->io::Result<Option<Self>> {
        let path=std::env::var_os("CLAWBOX_SNAPSHOT_STORE_CONFIG").map(PathBuf::from)
            .unwrap_or_else(||PathBuf::from("/run/clawbox-snapshot-store.json"));
        let config:Config=match File::open(path) {
            Ok(file)=>serde_json::from_reader(file).map_err(|e|invalid(e.to_string()))?,
            Err(e) if e.kind()==io::ErrorKind::NotFound=>return Ok(None),
            Err(e)=>return Err(e),
        };
        unsafe {
            let library=libc::dlopen(cpath(&config.library)?.as_ptr(),libc::RTLD_NOW|libc::RTLD_LOCAL);
            if library.is_null(){return Err(invalid(CStr::from_ptr(libc::dlerror()).to_string_lossy()));}
            let loaded=(||{
                Ok(Self {library,pager:std::ptr::null_mut(),registry:config.registry,
                    objects:Vec::new(),mappings:Vec::new(),open:symbol(library,b"cb_store_open\0")?,
                    open_raw:symbol(library,b"cb_store_open_raw\0")?,
                    close:symbol(library,b"cb_store_close\0")?,size:symbol(library,b"cb_store_size\0")?,
                    map:symbol(library,b"cb_pager_map\0")?,prefetch:symbol(library,b"cb_pager_prefetch\0")?,
                    start:symbol(library,b"cb_pager_start\0")?,pager_close:symbol(library,b"cb_pager_close\0")?,
                    error:symbol(library,b"cb_store_error\0")?})
            })();
            match loaded {Ok(value)=>Ok(Some(value)),Err(e)=>{libc::dlclose(library);Err(e)}}
        }
    }
    fn last_error(&self)->io::Error {unsafe{invalid(CStr::from_ptr((self.error)()).to_string_lossy())}}
    pub fn open(&mut self,source:&Path,private_increment:bool)->io::Result<Option<usize>> {
        let mut identity=[0u8;128];
        let count=unsafe{libc::getxattr(cpath(source)?.as_ptr(),b"user.clawbox.object\0".as_ptr() as _,
            identity.as_mut_ptr() as _,identity.len())};
        if count<0 {
            let error=io::Error::last_os_error();
            if error.raw_os_error()==Some(libc::ENODATA) {
                if !private_increment{return Ok(None);}
                let object=unsafe{(self.open_raw)(cpath(source)?.as_ptr())};
                if object.is_null(){return Err(self.last_error());}
                if unsafe{(self.size)(object)}!=fs::metadata(source)?.len() {
                    unsafe{(self.close)(object)};return Err(invalid("raw logical size mismatch"));
                }
                let index=self.objects.len();
                self.objects.push((object,None,source.to_path_buf()));
                return Ok(Some(index));
            }
            return Err(error);
        }
        let key=String::from_utf8(identity[..count as usize].to_vec()).map_err(|_|invalid("invalid tag"))?;
        if key.len()!=32||!key.bytes().all(|b|b.is_ascii_hexdigit()){return Err(invalid("invalid object identity"));}
        let lease=File::open(self.registry.join(format!("{}.lease",key)))?;
        if unsafe{libc::flock(lease.as_raw_fd(),libc::LOCK_SH)}!=0{return Err(io::Error::last_os_error());}
        let descriptor:Descriptor=serde_json::from_reader(File::open(self.registry.join(format!("{}.json",key)))?)
            .map_err(|e|invalid(e.to_string()))?;
        let object=unsafe{(self.open)(cpath(&descriptor.container)?.as_ptr())};
        if object.is_null(){return Err(self.last_error());}
        if unsafe{(self.size)(object)}!=descriptor.logical_bytes||descriptor.logical_bytes!=fs::metadata(source)?.len() {
            unsafe{(self.close)(object)};return Err(invalid("logical size mismatch"));
        }
        let index=self.objects.len();self.objects.push((object,Some(lease),source.to_path_buf()));
        Ok(Some(index))
    }
    pub fn map(&mut self,index:usize,address:Handle,offset:u64,length:u64)->io::Result<()> {
        unsafe {
            if self.pager.is_null() {
                let create:unsafe extern "C" fn()->Handle=symbol(self.library,b"cb_pager_create\0")?;
                self.pager=create();if self.pager.is_null(){return Err(self.last_error());}
            }
            let mapped=libc::mmap(address,length as usize,libc::PROT_READ|libc::PROT_WRITE,
                libc::MAP_PRIVATE|libc::MAP_ANONYMOUS|libc::MAP_FIXED,-1,0);
            if mapped==libc::MAP_FAILED{return Err(io::Error::last_os_error());}
            if (self.map)(self.pager,self.objects[index].0,address,offset,length)!=0{return Err(self.last_error());}
        }
        self.mappings.push(Mapping{source:self.objects[index].2.clone(),hva:address as u64,offset,length});
        Ok(())
    }
    pub fn prefetch(&mut self,address:Handle,length:u64)->io::Result<()> {
        if !self.pager.is_null()&&unsafe{(self.prefetch)(self.pager,address,length)}!=0{return Err(self.last_error());}
        Ok(())
    }
    pub fn start(&mut self)->io::Result<()> {
        if self.pager.is_null(){return Ok(());}
        self.mappings.sort_by_key(|mapping| mapping.hva);
        // Access sampling uses explicit anonymous HVA/GPA translations, never
        // guesses addresses from unrelated process mappings.
        let path=self.registry.join(format!("vm-{}.json",std::process::id()));
        let temporary=path.with_extension("pending");
        write_mappings(File::create(&temporary)?, &self.mappings)?;
        fs::rename(temporary,path)?;
        if unsafe{(self.start)(self.pager)}!=0{return Err(self.last_error());}Ok(())
    }
}
impl virtio_devices::reported_free::GuestFreeReclaim for Restore {
    unsafe fn reclaim(&self,address:usize,length:usize)->io::Result<()> {
        let end=address.checked_add(length).ok_or_else(||invalid("free range overflow"))?;
        let mut cursor=address;
        let discard:Discard=symbol(self.library,b"cb_pager_discard\0")?;
        for mapping in &self.mappings {
            let start=mapping.hva as usize;
            let limit=start+mapping.length as usize;
            if limit<=cursor{continue;}
            if start>=end{break;}
            if start>cursor {
                virtio_devices::reported_free::reset_private_pages(cursor,start-cursor)?;
                cursor=start;
            }
            let stop=end.min(limit);
            if discard(self.pager,cursor as _,(stop-cursor) as u64)!=0{return Err(self.last_error());}
            cursor=stop;
            if cursor==end{return Ok(());}
        }
        if cursor<end{virtio_devices::reported_free::reset_private_pages(cursor,end-cursor)?;}
        Ok(())
    }
}
impl Drop for Restore {
    fn drop(&mut self){unsafe{
        if !self.pager.is_null(){(self.pager_close)(self.pager);}
        let _=fs::remove_file(self.registry.join(format!("vm-{}.json",std::process::id())));
        for (object,_,_) in &self.objects{(self.close)(*object);}
        libc::dlclose(self.library);
    }}
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn registry_retains_every_mapping_and_reports_final_write_failure() {
        let mappings: Vec<_> = (0..2048).map(|i| Mapping {
            source: PathBuf::from(format!("g{}.mem", i % 3)),
            hva: 4096 * i, offset: 4096 * (2048 - i), length: 4096,
        }).collect();
        let mut bytes = Vec::new();
        write_mappings(&mut bytes, &mappings).unwrap();
        assert_eq!(bytes, serde_json::to_vec(&mappings).unwrap());
        // One mapping fits in the buffer, but the destination is too small.
        let mut short = [0u8; 1];
        assert_eq!(write_mappings(&mut short[..], &mappings[..1]).unwrap_err().kind(),
                   io::ErrorKind::WriteZero);
    }
}
