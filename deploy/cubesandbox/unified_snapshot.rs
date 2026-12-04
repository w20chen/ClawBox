//! Snapshot-only direct-I/O block store. Missing shmem pages are supplied by
//! the native pager before guest accesses resume; ordinary SSD mappings are
//! never used while the managed store is active.
use std::ffi::{CStr, CString};
use std::fs::{self, File};
use std::io;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::os::unix::io::{RawFd, AsRawFd};
use std::path::{Path, PathBuf};
use serde::Deserialize;

#[derive(Deserialize)]
struct Config { library: PathBuf, registry: PathBuf, socket: PathBuf }
#[derive(Deserialize)]
struct Descriptor { container: PathBuf, cache: PathBuf, numa_node: i32, logical_bytes: u64 }
type Handle = *mut libc::c_void;
type Open = unsafe extern "C" fn(*const libc::c_char, *const libc::c_char, i32) -> Handle;
type Create = unsafe extern "C" fn() -> Handle;
type Close = unsafe extern "C" fn(Handle);
type Fd = unsafe extern "C" fn(Handle) -> i32;
type Size = unsafe extern "C" fn(Handle) -> u64;
type Map = unsafe extern "C" fn(Handle, Handle, Handle, u64, u64) -> i32;
type Start = unsafe extern "C" fn(Handle) -> i32;
type Error = unsafe extern "C" fn() -> *const libc::c_char;

pub struct Restore {
    library: Handle, pager: Handle, registry: PathBuf,
    objects: Vec<Handle>, open: Open, close: Close, fd: Fd, offset: Size,
    size: Size, map: Map, start: Start, pager_close: Close, error: Error,
}
// Only called under MemoryManager's lock; pager workers use their own C locks.
unsafe impl Send for Restore {}
unsafe impl Sync for Restore {}

fn invalid(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::Other, format!("CLAWBOX_UNIFIED_SNAPSHOT_V1: {}",message.into()))
}
fn cpath(path: &Path) -> io::Result<CString> {
    CString::new(path.as_os_str().as_bytes()).map_err(|_|invalid("NUL in snapshot path"))
}
pub fn direct_snapshot_output(file: File) -> io::Result<File> {
    let config=std::env::var_os("CLAWBOX_SNAPSHOT_STORE_CONFIG")
        .map(PathBuf::from).unwrap_or_else(||PathBuf::from("/run/clawbox-snapshot-store.json"));
    if config.exists() { unsafe {
        let mut fs: libc::statfs=std::mem::zeroed();
        if libc::fstatfs(file.as_raw_fd(),&mut fs)!=0{return Err(io::Error::last_os_error());}
        if fs.f_type!=0x01021994 {
            let flags=libc::fcntl(file.as_raw_fd(),libc::F_GETFL);
            if flags<0||libc::fcntl(file.as_raw_fd(),libc::F_SETFL,flags|libc::O_DIRECT)<0 {
                return Err(io::Error::last_os_error());
            }
        }
    }}
    Ok(file)
}
unsafe fn symbol<T: Copy>(library: Handle, name: &[u8]) -> io::Result<T> {
    let address=libc::dlsym(library,name.as_ptr() as _);
    if address.is_null() { return Err(invalid(format!("missing library symbol {:?}",name))); }
    Ok(std::mem::transmute_copy(&address))
}

impl Restore {
    pub fn load() -> io::Result<Option<Self>> {
        let config_path=std::env::var_os("CLAWBOX_SNAPSHOT_STORE_CONFIG")
            .map(PathBuf::from).unwrap_or_else(||PathBuf::from("/run/clawbox-snapshot-store.json"));
        let config: Config=match File::open(config_path) {
            Ok(file)=>serde_json::from_reader(file).map_err(|e|invalid(e.to_string()))?,
            Err(e) if e.kind()==io::ErrorKind::NotFound=>return Ok(None),
            Err(e)=>return Err(e),
        };
        unsafe {
            let library=libc::dlopen(cpath(&config.library)?.as_ptr(),libc::RTLD_NOW|libc::RTLD_LOCAL);
            if library.is_null(){return Err(invalid(CStr::from_ptr(libc::dlerror()).to_string_lossy()));}
            let loaded=(||{
                let create: Create=symbol(library,b"cb_pager_create\0")?;
                let service: unsafe extern "C" fn(*const libc::c_char)->i32=symbol(library,b"cb_store_set_service\0")?;
                if service(cpath(&config.socket)?.as_ptr())!=0{return Err(invalid("cannot configure page service"));}
                let error: Error=symbol(library,b"cb_store_error\0")?;
                let mut result=Self { library, pager:std::ptr::null_mut(), registry:config.registry,
                    objects:Vec::new(), open:symbol(library,b"cb_store_open\0")?,
                    close:symbol(library,b"cb_store_close\0")?, fd:symbol(library,b"cb_store_mapping_fd\0")?,
                    offset:symbol(library,b"cb_store_mapping_offset\0")?, size:symbol(library,b"cb_store_size\0")?,
                    map:symbol(library,b"cb_pager_map\0")?, start:symbol(library,b"cb_pager_start\0")?,
                    pager_close:symbol(library,b"cb_pager_close\0")?, error };
                result.pager=create();
                if result.pager.is_null(){return Err(result.last_error());}
                Ok(result)
            })();
            // Once constructed, Restore::drop owns the handle (also on errors).
            loaded.map(Some)
        }
    }
    fn last_error(&self)->io::Error { unsafe {invalid(CStr::from_ptr((self.error)()).to_string_lossy())} }
    pub fn open(&mut self, source: &Path)->io::Result<(usize,RawFd,u64)> {
        let source_c=cpath(source)?;
        let mut identity=[0u8;128];
        let count=unsafe {libc::getxattr(source_c.as_ptr(),b"user.clawbox.object\0".as_ptr() as _,
            identity.as_mut_ptr() as _,identity.len())};
        let key=if count>=0 {
            String::from_utf8(identity[..count as usize].to_vec()).map_err(|_|invalid("invalid object tag"))?
        } else {
            let error=io::Error::last_os_error();
            if error.raw_os_error()!=Some(libc::ENODATA) {return Err(error);}
            let m=fs::metadata(source)?;
            format!("{:x}-{:x}-{:x}-{:x}-{:x}",m.dev(),m.ino(),m.size(),m.mtime(),m.mtime_nsec())
        };
        if key.is_empty()||!key.bytes().all(|b|b.is_ascii_hexdigit()||b==b'-') {return Err(invalid("invalid object identity"));}
        // The controller uses this same stable lease during atomic descriptor
        // replacement. Read the descriptor only after obtaining the lease.
        let lease=File::open(self.registry.join(format!("{}.lease",key)))?;
        if unsafe {libc::flock(lease.as_raw_fd(),libc::LOCK_SH)}!=0{return Err(io::Error::last_os_error());}
        let descriptor: Descriptor=serde_json::from_reader(File::open(self.registry.join(format!("{}.json",key)))?)
            .map_err(|e|invalid(e.to_string()))?;
        let object=unsafe {(self.open)(cpath(&descriptor.container)?.as_ptr(),cpath(&descriptor.cache)?.as_ptr(),descriptor.numa_node)};
        if object.is_null(){return Err(self.last_error());}
        let size=unsafe {(self.size)(object)};
        if size!=descriptor.logical_bytes||size!=fs::metadata(source)?.len() {
            unsafe {(self.close)(object)};return Err(invalid("snapshot object logical size mismatch"));
        }
        let index=self.objects.len();self.objects.push(object);
        Ok((index,unsafe {(self.fd)(object)},unsafe {(self.offset)(object)}))
    }
    pub fn map(&mut self,index:usize,address:Handle,offset:u64,length:u64)->io::Result<()> {
        if unsafe {(self.map)(self.pager,self.objects[index],address,offset,length)}!=0 {return Err(self.last_error());}
        Ok(())
    }
    pub fn start(&mut self)->io::Result<()> {
        if unsafe {(self.start)(self.pager)}!=0{return Err(self.last_error());}Ok(())
    }
}
impl Drop for Restore {
    fn drop(&mut self) { unsafe {
        if !self.pager.is_null(){(self.pager_close)(self.pager);}
        for object in &self.objects {(self.close)(*object);}
        libc::dlclose(self.library);
    }}
}
