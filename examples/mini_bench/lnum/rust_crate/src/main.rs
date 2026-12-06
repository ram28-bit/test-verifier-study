//! lnum - number the lines of files (or stdin), restarting at 1 for every file.
//!
//! usage: lnum [-b] [-c] [-z] [--] [FILE...]

use std::env;
use std::ffi::OsString;
use std::fs;
use std::io::{self, BufWriter, Read, Write};
use std::os::unix::ffi::OsStrExt;
use std::process;

#[derive(Default)]
struct Opts {
    skip_blank: bool,
    checksum: bool,
    nul: bool,
}

fn find_term(buf: &[u8], nul: bool) -> Option<usize> {
    if nul {
        buf.iter().position(|&b| b == 0)
    } else {
        buf.iter().position(|&b| b == b'\n')
    }
}

fn number_lines<W: Write>(data: &[u8], opts: &Opts, out: &mut W, n: &mut u64) -> io::Result<()> {
    let mut rest = data;
    while !rest.is_empty() {
        let (line, terminated, next) = match find_term(rest, opts.nul) {
            Some(p) => (&rest[..p], true, &rest[p + 1..]),
            None => (rest, false, &rest[rest.len()..]),
        };
        if opts.skip_blank && line.is_empty() {
            out.write_all(b"      \t")?;
        } else {
            *n += 1;
            write!(out, "{:>6}\t", *n)?;
        }
        out.write_all(line)?;
        if terminated {
            out.write_all(&[if opts.nul { 0 } else { b'\n' }])?;
        }
        rest = next;
    }
    Ok(())
}

fn checksum_update(sum: u32, data: &[u8]) -> u32 {
    let mut s = sum;
    for &b in data {
        s = s.wrapping_mul(31).wrapping_add(b as u32);
    }
    s
}

fn main() {
    let mut opts = Opts::default();
    let mut files: Vec<OsString> = Vec::new();
    let mut parsing_opts = true;
    for arg in env::args_os().skip(1) {
        let bytes = arg.as_bytes();
        if parsing_opts && bytes == b"--" {
            parsing_opts = false;
            continue;
        }
        if parsing_opts && bytes.len() > 1 && bytes[0] == b'-' {
            match bytes {
                b"-b" => opts.skip_blank = true,
                b"-c" => opts.checksum = true,
                b"-z" => opts.nul = true,
                _ => {
                    eprintln!("lnum: invalid option");
                    process::exit(2);
                }
            }
            continue;
        }
        files.push(arg);
    }
    if files.is_empty() {
        files.push(OsString::from("-"));
    }

    let stdout = io::stdout();
    let mut out = BufWriter::new(stdout.lock());
    let mut status = 0;
    let mut sum: u32 = 0;
    let mut count: u64 = 0;
    for path in &files {
        let data: Vec<u8> = if path.as_bytes() == b"-" {
            let mut buf = Vec::new();
            io::stdin().lock().read_to_end(&mut buf).ok();
            buf
        } else {
            match fs::read(path) {
                Ok(d) => d,
                Err(_) => {
                    let mut err = io::stderr();
                    let _ = err.write_all(b"lnum: ");
                    let _ = err.write_all(path.as_bytes());
                    let _ = err.write_all(b": cannot open\n");
                    status = 1;
                    continue;
                }
            }
        };
        if number_lines(&data, &opts, &mut out, &mut count).is_err() {
            break;
        }
        if opts.checksum {
            sum = checksum_update(sum, &data);
        }
        count = 0; // numbering restarts for the next file
    }
    if opts.checksum {
        eprintln!("checksum: {}", sum);
    }
    let _ = out.flush();
    if status != 0 {
        process::exit(status);
    }
}
