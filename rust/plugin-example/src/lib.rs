use autopilot_plugin_sdk::{ABI_VERSION, dispatch};

#[unsafe(no_mangle)]
pub extern "C" fn autopilot_plugin_abi() -> u32 {
    ABI_VERSION
}

/// # Safety
/// The caller supplies readable input ranges and a writable, disjoint output range.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn autopilot_plugin_call(
    operation: *const u8,
    operation_len: usize,
    payload: *const u8,
    payload_len: usize,
    output: *mut u8,
    capacity: usize,
) -> i32 {
    unsafe {
        dispatch(
            (operation, operation_len),
            (payload, payload_len),
            (output, capacity),
            |name, input| {
                #[cfg(feature = "isolation-probe")]
                if name == "probe" {
                    return isolation_probe(input);
                }
                (name == "describe").then(|| {
                    format!(r#"{{"runtime":"rust","input_bytes":{}}}"#, input.len()).into_bytes()
                })
            },
        )
    }
}

#[cfg(feature = "isolation-probe")]
fn isolation_probe(input: &[u8]) -> Option<Vec<u8>> {
    let encoded = input
        .strip_prefix(b"{\"file_hex\":\"")?
        .strip_suffix(b"\"}")?;
    let (pairs, remainder) = encoded.as_chunks::<2>();
    if !remainder.is_empty() {
        return None;
    }
    let path: Option<Vec<_>> = pairs
        .iter()
        .map(|pair| u8::from_str_radix(std::str::from_utf8(pair).ok()?, 16).ok())
        .collect();
    let path = String::from_utf8(path?).ok()?;
    let denied = std::fs::read(path).is_err();
    let child_denied = std::process::Command::new(std::env::current_exe().ok()?)
        .arg("--version")
        .output()
        .is_err();
    Some(format!(r#"{{"file_denied":{denied},"child_denied":{child_denied}}}"#).into_bytes())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exports_version_and_describes_json_input() {
        assert_eq!(autopilot_plugin_abi(), 1);
        let payload = br#"{"x":1}"#;
        let mut output = [0; 128];
        for operation in [b"describe".as_slice(), b"unknown".as_slice()] {
            let size = unsafe {
                autopilot_plugin_call(
                    operation.as_ptr(),
                    operation.len(),
                    payload.as_ptr(),
                    payload.len(),
                    output.as_mut_ptr(),
                    output.len(),
                )
            };
            if operation == b"describe" {
                assert_eq!(
                    &output[..size as usize],
                    br#"{"runtime":"rust","input_bytes":7}"#
                );
            } else {
                assert!(size < 0);
            }
        }
    }
}
