use std::io::{Read, Write};
use std::net::TcpListener;

fn main() {
    let listener = TcpListener::bind("0.0.0.0:7000").expect("could not open port 7000");
    println!("listening on 7000");
    for stream in listener.incoming() {
        let mut stream = stream.expect("connection failed");
        let mut request = [0; 1024];
        let _ = stream.read(&mut request);
        let body = "hello from rust";
        let reply = format!("HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}", body.len(), body);
        let _ = stream.write_all(reply.as_bytes());
    }
}
