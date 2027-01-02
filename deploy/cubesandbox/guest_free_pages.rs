//! Guest-owned free reports, distinct from snapshot contents and host page age.
use std::collections::BTreeMap;
use std::io;
use std::sync::{Arc, Mutex};
use vm_memory::{Address, GuestAddress, GuestMemory, GuestMemoryRegion};
use crate::GuestMemoryMmap;

const MAX_FREE_RANGES: usize = 4096;

pub trait GuestFreeReclaim: Send + Sync {
    /// The caller owns these aligned guest RAM addresses and keeps them out
    /// of the guest allocator until this call returns.
    unsafe fn reclaim(&self, address: usize, length: usize) -> io::Result<()>;
}

/// Replace only private, guest-reported free RAM. Never punch backing files:
/// they can be immutable templates or ancestors shared by another sandbox.
pub unsafe fn reset_private_pages(address: usize, length: usize) -> io::Result<()> {
    let mapped = libc::mmap(address as _, length, libc::PROT_READ | libc::PROT_WRITE,
        libc::MAP_PRIVATE | libc::MAP_ANONYMOUS | libc::MAP_FIXED, -1, 0);
    if mapped == libc::MAP_FAILED { return Err(io::Error::last_os_error()); }
    Ok(())
}

pub struct ReportedFreeRanges {
    ranges: Mutex<BTreeMap<u64, u64>>,
    reclaimer: Mutex<Option<Arc<dyn GuestFreeReclaim>>>,
    page: u64,
}

impl ReportedFreeRanges {
    pub fn new() -> Self {
        Self { ranges: Mutex::default(), reclaimer: Mutex::default(),
               page: unsafe { libc::sysconf(libc::_SC_PAGESIZE) } as u64 }
    }

    /// Install after all restored mappings are finalized, before devices run.
    pub fn set_reclaimer(&self, reclaimer: Arc<dyn GuestFreeReclaim>) {
        *self.reclaimer.lock().unwrap() = Some(reclaimer);
    }

    fn insert(ranges: &mut BTreeMap<u64, u64>, mut start: u64, mut end: u64) -> bool {
        if let Some((&left, &right)) = ranges.range(..=start).next_back() {
            if right >= start { start = left; }
        }
        while let Some((&left, &right)) = ranges.range(start..).next() {
            if left > end { break; }
            end = end.max(right);
            ranges.remove(&left);
        }
        if ranges.len() == MAX_FREE_RANGES { return false; }
        ranges.insert(start, end);
        true
    }

    pub fn report(&self, memory: &GuestMemoryMmap, base: GuestAddress, length: usize)
        -> io::Result<()>
    {
        let invalid = || io::Error::new(io::ErrorKind::InvalidInput, "free report outside aligned private guest RAM");
        let region = memory.find_region(base).ok_or_else(invalid)?;
        let offset = base.0 - region.start_addr().0;
        let end = base.0.checked_add(length as u64).ok_or_else(invalid)?;
        if length == 0 || length as u64 > region.len()-offset { return Err(invalid()); }
        // A report is a hint. Sub-host-page and shared RAM cannot be safely
        // reclaimed here; leave them intact without inventing freed bytes.
        if base.0 % self.page != 0 || end % self.page != 0 || offset % self.page != 0
            || region.flags() & libc::MAP_PRIVATE == 0 { return Ok(()); }
        let mut ranges = self.ranges.lock().unwrap();
        if !Self::insert(&mut ranges, base.0, end) { return Ok(()); }
        let address = unsafe { region.as_ptr().add(offset as usize) } as usize;
        if let Some(reclaimer) = self.reclaimer.lock().unwrap().as_ref() {
            unsafe { reclaimer.reclaim(address, length) }
        } else {
            unsafe { reset_private_pages(address, length) }
        }
    }

    /// Devices and vCPUs are stopped. Reports mark dirty coverage, not zero
    /// contents: the guest may have reused a reported page before freezing.
    /// Keep every report if snapshot publication fails, including retries
    /// after the VM's dirty bitmap has already been consumed.
    pub fn publish<E>(&self, memory: &GuestMemoryMmap, send: impl FnOnce() -> Result<(), E>)
        -> Result<(), E>
    {
        let mut ranges = self.ranges.lock().unwrap();
        for region in memory.iter() {
            let base = region.start_addr().raw_value();
            for (&start, &end) in ranges.range(..=region.last_addr().raw_value()).rev() {
                if end <= base { break; }
                let offset = start.saturating_sub(base);
                let length = (end-base).min(region.len())-offset;
                region.bitmap().set_addr_range(offset as usize, length as usize);
            }
        }
        send()?;
        ranges.clear();
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use vm_memory::Bytes;

    #[test]
    fn reports_release_then_preserve_reuse_across_failed_publish() {
        let reports = ReportedFreeRanges::new();
        let page = reports.page as usize;
        let memory = GuestMemoryMmap::from_ranges(&[(GuestAddress(0), 3*page)]).unwrap();
        memory.write_slice(&vec![0x5a; 3*page], GuestAddress(0)).unwrap();
        assert!(reports.report(&memory, GuestAddress(2*page as u64), 2*page).is_err());
        assert_eq!(memory.read_obj::<u8>(GuestAddress(2*page as u64)).unwrap(), 0x5a);
        reports.report(&memory, GuestAddress(page as u64), page).unwrap();
        assert_eq!(memory.read_obj::<u8>(GuestAddress(page as u64)).unwrap(), 0);
        assert_eq!(memory.read_obj::<u8>(GuestAddress(0)).unwrap(), 0x5a);
        memory.write_obj(0x7bu8, GuestAddress(page as u64)).unwrap();
        let bitmap = memory.find_region(GuestAddress(0)).unwrap().bitmap();
        bitmap.reset();
        for success in [false, true] {
            let result = reports.publish(&memory, || {
                assert_eq!(bitmap.get_and_reset(), [2]);
                assert_eq!(memory.read_obj::<u8>(GuestAddress(page as u64)).unwrap(), 0x7b);
                if success { Ok(()) } else { Err(()) }
            });
            assert_eq!(result.is_ok(), success);
        }
        reports.publish(&memory, || Ok::<_, ()>(())).unwrap();
        assert_eq!(bitmap.get_and_reset(), [0]);
    }

    #[test]
    fn report_capacity_still_allows_merging() {
        let mut ranges = BTreeMap::new();
        for start in (0..MAX_FREE_RANGES as u64*2).step_by(2) {
            assert!(ReportedFreeRanges::insert(&mut ranges, start, start+1));
        }
        assert!(!ReportedFreeRanges::insert(&mut ranges, 10000, 10001));
        assert!(ReportedFreeRanges::insert(&mut ranges, 1, 4));
        assert_eq!(ranges[&0], 5);
    }
}
