//! Codec header readers. Media remains compressed throughout the relay.

pub fn rbsp(data: &[u8]) -> Vec<u8> {
    let mut result = Vec::with_capacity(data.len());
    let mut zeros = 0;
    for &byte in data {
        if zeros >= 2 && byte == 3 { zeros = 0; continue; }
        result.push(byte);
        zeros = if byte == 0 { zeros + 1 } else { 0 };
    }
    result
}

pub fn hevc_codec(sps: &[u8]) -> Result<String, i32> {
    if sps.len() < 15 { return Err(-20); }
    let data = rbsp(&sps[2..]);
    if data.len() < 13 { return Err(-20); }
    // SPS starts with one byte before general profile_tier_level.
    let space = ["", "A", "B", "C"][(data[1] >> 6) as usize];
    let profile = data[1] & 31;
    let tier = if data[1] & 32 != 0 { 'H' } else { 'L' };
    let compatibility = u32::from_be_bytes(data[2..6].try_into().unwrap()).reverse_bits();
    let mut result = format!("hev1.{space}{profile}.{compatibility:X}.{tier}{}", data[12]);
    let constraints = &data[6..12];
    if let Some(last) = constraints.iter().rposition(|b| *b != 0) {
        for byte in &constraints[..=last] { result.push_str(&format!(".{byte:02X}")); }
    }
    Ok(result)
}

struct Bits<'a> { data: &'a [u8], bit: usize }
impl Bits<'_> {
    fn read(&mut self, count: usize) -> Result<u32, i32> {
        if count > 32 || self.bit + count > self.data.len() * 8 { return Err(-21); }
        let mut value = 0;
        for _ in 0..count {
            value = (value << 1) | ((self.data[self.bit / 8] >> (7 - self.bit % 8)) & 1) as u32;
            self.bit += 1;
        }
        Ok(value)
    }
    fn uvlc(&mut self) -> Result<(), i32> {
        let mut zeros = 0;
        while self.read(1)? == 0 {
            zeros += 1;
            if zeros >= 32 { return Ok(()); }
        }
        self.read(zeros)?;
        Ok(())
    }
}

pub fn av1_sequence(data: &[u8]) -> Result<(String, bool), i32> {
    let mut bits = Bits { data, bit: 0 };
    let profile = bits.read(3)?;
    // The relay negotiates SDR Main8 only, so bit depth is exactly 8.
    if profile != 0 { return Err(-22); }
    bits.read(1)?; // still_picture
    let reduced = bits.read(1)? != 0;
    let level;
    let mut tier = 0;
    if reduced {
        level = bits.read(5)?;
    } else {
        if bits.read(1)? != 0 { // timing_info_present_flag
            bits.read(32)?; // num_units_in_display_tick
            bits.read(32)?; // time_scale
            if bits.read(1)? != 0 { bits.uvlc()?; }
            if bits.read(1)? != 0 { // decoder_model_info_present_flag
                bits.read(5)?; bits.read(32)?; bits.read(5)?; bits.read(5)?;
            }
        }
        bits.read(1)?; // initial_display_delay_present_flag
        bits.read(5)?; // operating_points_cnt_minus_1
        bits.read(12)?; // operating_point_idc[0]
        level = bits.read(5)?;
        if level > 7 { tier = bits.read(1)?; }
    }
    Ok((format!("av01.{profile}.{level:02}{}.08", if tier == 0 { 'M' } else { 'H' }), reduced))
}

pub fn av1_keyframe(data: &[u8], reduced: bool) -> Result<bool, i32> {
    if reduced { return Ok(true); }
    let mut bits = Bits { data, bit: 0 };
    if bits.read(1)? != 0 { return Ok(false); } // show_existing_frame
    let kind = bits.read(2)?;
    let show = bits.read(1)?;
    Ok(kind == 0 && show != 0)
}

pub fn leb128(data: &[u8], offset: &mut usize) -> Result<usize, i32> {
    let mut value: u64 = 0;
    for i in 0..8 {
        let byte = *data.get(*offset).ok_or(-23)?;
        *offset += 1;
        value |= ((byte & 127) as u64) << (7 * i);
        if byte & 128 == 0 { return usize::try_from(value).map_err(|_| -23); }
    }
    Err(-23)
}
