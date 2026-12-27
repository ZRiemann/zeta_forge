use std::ffi::c_ulong;
use std::process::ExitCode;

#[link(name = "crypto", kind = "static")]
extern "C" {
    fn OpenSSL_version_num() -> c_ulong;
}

#[link(name = "nng", kind = "static")]
extern "C" {
    fn nng_version() -> *const std::ffi::c_char;
}

fn main() -> ExitCode {
    // NNG owns the immutable, NUL-terminated library version string.
    let nng = unsafe { std::ffi::CStr::from_ptr(nng_version()) };
    println!("NNG version: {nng:?}");
    // This OpenSSL API takes no pointers and returns the linked library's version.
    let version = unsafe { OpenSSL_version_num() };
    println!("OpenSSL version: {version:#x}");
    if nng.to_bytes().starts_with(b"2.") && version >= 0x3000_0000 {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
