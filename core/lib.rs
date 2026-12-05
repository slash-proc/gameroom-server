//! Shared server/browser media core. No OS, runtime, JS or package dependencies.
//! One instance per stream. Wire packets are documented in PROTOCOL.md.
use std::cell::UnsafeCell;
mod codecs;

const MAX: usize = 4 * 1024 * 1024;
struct Buffers {
    input: [u8; MAX + 32],
    output: [u8; MAX],
    sps: [u8; 1024],
    pps: [u8; 1024],
    config: [u8; 2060],
    sps_len: usize,
    pps_len: usize,
    config_len: usize,
    output_len: usize,
    kind: u32,
    flags: u32,
    codec: u32,
    timestamp: u64,
    duration: u32,
    sequence: u32,
    revision: u32,
    format: u32,
    codec_name: [u8; 64],
    codec_name_len: usize,
    av1_reduced: bool,
}
// Host calls are synchronous, never concurrent within an instance.
struct Shared(UnsafeCell<Buffers>);
unsafe impl Sync for Shared {}
static STATE: Shared = Shared(UnsafeCell::new(Buffers {
    input: [0; MAX + 32], output: [0; MAX], sps: [0; 1024], pps: [0; 1024],
    config: [0; 2060], sps_len: 0, pps_len: 0, config_len: 0, output_len: 0,
    kind: 0, flags: 0, codec: 0, timestamp: 0, duration: 0, sequence: 0, revision: 0,
    format: 0, codec_name: [0; 64], codec_name_len: 0, av1_reduced: false,
}));

#[unsafe(no_mangle)]
pub extern "C" fn input_ptr() -> *mut u8 {
    unsafe { (*STATE.0.get()).input.as_mut_ptr() }
}
#[unsafe(no_mangle)]
pub extern "C" fn input_capacity() -> u32 { (MAX + 32) as u32 }
#[unsafe(no_mangle)]
pub extern "C" fn output_ptr() -> *const u8 {
    unsafe { (*STATE.0.get()).output.as_ptr() }
}
#[unsafe(no_mangle)]
pub extern "C" fn config_ptr() -> *const u8 {
    unsafe { (*STATE.0.get()).config.as_ptr() }
}
#[unsafe(no_mangle)]
pub extern "C" fn codec_string_ptr() -> *const u8 {
    unsafe { (*STATE.0.get()).codec_name.as_ptr() }
}

macro_rules! getter {
    ($name:ident, $field:ident, $ty:ty) => {
        #[unsafe(no_mangle)]
        pub extern "C" fn $name() -> $ty { unsafe { (*STATE.0.get()).$field as $ty } }
    };
}
getter!(output_len, output_len, u32);
getter!(config_len, config_len, u32);
getter!(packet_kind, kind, u32);
getter!(packet_flags, flags, u32);
getter!(codec_id, codec, u32);
getter!(timestamp_us, timestamp, u64);
getter!(duration_us, duration, u32);
getter!(sequence, sequence, u32);
getter!(config_revision, revision, u32);
getter!(codec_string_len, codec_name_len, u32);
getter!(video_format, format, u32);

fn start_code(bytes: &[u8], from: usize) -> Option<(usize, usize)> {
    let mut i = from;
    while i + 2 < bytes.len() {
        if bytes[i] == 0 && bytes[i + 1] == 0 {
            if bytes[i + 2] == 1 { return Some((i, i + 3)); }
            if i + 3 < bytes.len() && bytes[i + 2] == 0 && bytes[i + 3] == 1 {
                return Some((i, i + 4));
            }
        }
        i += 1;
    }
    None
}

impl Buffers {
    fn parse(&mut self, length: usize) -> Result<u32, i32> {
        self.output_len = 0;
        if !(33..=MAX + 32).contains(&length) { return Err(-1); }
        let b = &self.input[..length];
        if &b[..4] != b"GSW1" || b[4] != 1 { return Err(-2); }
        let size = u32::from_le_bytes(b[12..16].try_into().unwrap()) as usize;
        if size != length - 32 || b[28..32] != [0; 4] { return Err(-3); }
        self.kind = b[5] as u32;
        self.flags = b[6] as u32;
        self.sequence = u32::from_le_bytes(b[8..12].try_into().unwrap());
        self.timestamp = u64::from_le_bytes(b[16..24].try_into().unwrap());
        self.duration = u32::from_le_bytes(b[24..28].try_into().unwrap());
        if self.flags & !1 != 0 || self.duration == 0 { return Err(-4); }
        if self.kind == 2 {
            if size > 4096 || self.flags != 0 || b[7] != 0 { return Err(-5); }
            self.output[..size].copy_from_slice(&b[32..]);
            self.output_len = size;
            return Ok(2);
        }
        if self.kind != 1 { return Err(-6); }
        let format = if b[7] == 0 { 1 } else { b[7] as u32 };
        if self.format != 0 && self.format != format { return Err(-24); }
        self.format = format;
        if format == 2 { return self.parse_hevc(length); }
        if format == 3 { return self.parse_av1(length); }
        if format != 1 { return Err(-24); }
        let data = &b[32..];
        let Some((pos, mut begin)) = start_code(data, 0) else { return Err(-7); };
        if pos != 0 { return Err(-7); }
        let mut idr = false;
        let mut picture = false;
        let mut changed = false;
        loop {
            let next = start_code(data, begin);
            let mut end = next.map_or(data.len(), |x| x.0);
            // trailing_zero_8bits aren't part of the NAL unit.
            while end > begin && data[end - 1] == 0 { end -= 1; }
            if end <= begin || data[begin] & 0x80 != 0 { return Err(-8); }
            let nal = &data[begin..end];
            match nal[0] & 31 {
                1 => picture = true,
                5 => { picture = true; idr = true; }
                7 => {
                    if nal.len() < 4 || nal.len() > self.sps.len() { return Err(-9); }
                    changed |= self.sps_len != nal.len() || &self.sps[..self.sps_len] != nal;
                    self.sps[..nal.len()].copy_from_slice(nal);
                    self.sps_len = nal.len();
                    self.codec = ((nal[1] as u32) << 16) | ((nal[2] as u32) << 8) | nal[3] as u32;
                    let name = format!("avc1.{:06x}", self.codec);
                    self.codec_name[..name.len()].copy_from_slice(name.as_bytes());
                    self.codec_name_len = name.len();
                }
                8 => {
                    if nal.len() < 2 || nal.len() > self.pps.len() { return Err(-9); }
                    changed |= self.pps_len != nal.len() || &self.pps[..self.pps_len] != nal;
                    self.pps[..nal.len()].copy_from_slice(nal);
                    self.pps_len = nal.len();
                }
                6 | 9 | 12 => (),
                _ => return Err(-10),
            }
            let out = self.output_len;
            if out + 4 + nal.len() > self.output.len() { return Err(-11); }
            self.output[out..out + 4].copy_from_slice(&(nal.len() as u32).to_be_bytes());
            self.output[out + 4..out + 4 + nal.len()].copy_from_slice(nal);
            self.output_len += 4 + nal.len();
            if let Some((_, n)) = next { begin = n; } else { break; }
        }
        if !picture || idr != (self.flags & 1 != 0) { return Err(-12); }
        if self.sps_len > 0 && self.pps_len > 0 && changed {
            let c = &mut self.config;
            c[..6].copy_from_slice(&[1, self.sps[1], self.sps[2], self.sps[3], 0xff, 0xe1]);
            c[6..8].copy_from_slice(&(self.sps_len as u16).to_be_bytes());
            c[8..8 + self.sps_len].copy_from_slice(&self.sps[..self.sps_len]);
            let p = 8 + self.sps_len;
            c[p] = 1;
            c[p + 1..p + 3].copy_from_slice(&(self.pps_len as u16).to_be_bytes());
            c[p + 3..p + 3 + self.pps_len].copy_from_slice(&self.pps[..self.pps_len]);
            self.config_len = p + 3 + self.pps_len;
            self.revision = self.revision.wrapping_add(1);
        }
        if idr && self.config_len == 0 { return Err(-13); }
        Ok(1)
    }

    fn parse_hevc(&mut self, length: usize) -> Result<u32, i32> {
        let data = &self.input[32..length];
        let Some((0, mut begin)) = start_code(data, 0) else { return Err(-7); };
        let (mut picture, mut key, mut vps, mut sps, mut pps) = (false, false, false, false, false);
        loop {
            let next = start_code(data, begin);
            let end = next.map_or(data.len(), |v| v.0);
            if end < begin + 2 || data[begin] & 0x80 != 0 || data[begin + 1] & 7 == 0 { return Err(-8); }
            let nal = &data[begin..end];
            let kind = (nal[0] >> 1) & 63;
            match kind {
                0..=31 => { picture = true; key |= (16..=23).contains(&kind); }
                32 => vps = true,
                33 => {
                    sps = true;
                    if nal.len() > self.sps.len() { return Err(-9); }
                    if self.sps_len != nal.len() || &self.sps[..self.sps_len] != nal {
                        let name = codecs::hevc_codec(nal)?;
                        self.codec_name[..name.len()].copy_from_slice(name.as_bytes());
                        self.codec_name_len = name.len();
                        self.sps[..nal.len()].copy_from_slice(nal);
                        self.sps_len = nal.len();
                        self.revision = self.revision.wrapping_add(1);
                    }
                }
                34 => pps = true,
                35..=40 => (),
                _ => return Err(-10),
            }
            if let Some((_, n)) = next { begin = n; } else { break; }
        }
        if !picture || key != (self.flags & 1 != 0) { return Err(-12); }
        if key && !(vps && sps && pps) { return Err(-13); }
        if self.codec_name_len == 0 { return Err(-13); }
        self.output[..data.len()].copy_from_slice(data);
        self.output_len = data.len();
        Ok(1)
    }

    fn parse_av1(&mut self, length: usize) -> Result<u32, i32> {
        let data = &self.input[32..length];
        let (mut offset, mut picture, mut sequence, mut key) = (0, false, false, false);
        while offset < data.len() {
            let header = data[offset];
            offset += 1;
            if header & 0x81 != 0 || header & 2 == 0 { return Err(-25); }
            let kind = (header >> 3) & 15;
            if header & 4 != 0 {
                let extension = *data.get(offset).ok_or(-25)?;
                if extension & 7 != 0 { return Err(-25); }
                offset += 1;
            }
            let size = codecs::leb128(data, &mut offset)?;
            let end = offset.checked_add(size).filter(|end| *end <= data.len()).ok_or(-25)?;
            let obu = &data[offset..end];
            match kind {
                1 => {
                    sequence = true;
                    if size == 0 || size > self.sps.len() { return Err(-9); }
                    if self.sps_len != size || &self.sps[..self.sps_len] != obu {
                        let (name, reduced) = codecs::av1_sequence(obu)?;
                        self.codec_name[..name.len()].copy_from_slice(name.as_bytes());
                        self.codec_name_len = name.len();
                        self.av1_reduced = reduced;
                        self.sps[..size].copy_from_slice(obu);
                        self.sps_len = size;
                        self.revision = self.revision.wrapping_add(1);
                    }
                }
                3 | 6 => { picture = true; key |= codecs::av1_keyframe(obu, self.av1_reduced)?; }
                2 | 4 | 5 | 7 | 15 => (),
                _ => return Err(-25),
            }
            offset = end;
        }
        if !picture || key != (self.flags & 1 != 0) { return Err(-12); }
        if self.codec_name_len == 0 || (key && !sequence) { return Err(-13); }
        self.output[..data.len()].copy_from_slice(data);
        self.output_len = data.len();
        Ok(1)
    }
}

/// Returns 1=video, 2=audio, or a negative error. H.264 output is AVCC;
/// HEVC is Annex B; AV1 is low-overhead OBUs. The latter two use in-band headers.
#[unsafe(no_mangle)]
pub extern "C" fn process_packet(length: u32) -> i32 {
    unsafe { (*STATE.0.get()).parse(length as usize).map_or_else(|e| e, |v| v as i32) }
}
