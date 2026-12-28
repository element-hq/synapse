/*
 * This file is licensed under the Affero General Public License (AGPL) version 3.
 *
 * Copyright (C) 2026 Element Creations Ltd
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU Affero General Public License as
 * published by the Free Software Foundation, either version 3 of the
 * License, or (at your option) any later version.
 *
 * See the GNU Affero General Public License for more details:
 * <https://www.gnu.org/licenses/agpl-3.0.html>.
 */

use std::{
    io,
    net::{SocketAddr, ToSocketAddrs},
    panic::{self, AssertUnwindSafe},
    sync::{mpsc, Arc, Mutex},
    thread,
};

use async_trait::async_trait;
use tokio::sync::oneshot;

use super::AddrLookup;

/// Shared by every homeserver in the process and never stopped, as
/// `getaddrinfo` can't be cancelled.
static POOL: Mutex<Option<Arc<Pool>>> = Mutex::new(None);

type Job = Box<dyn FnOnce() + Send>;

/// Threads that run queued jobs in the order they were queued. Kept apart from
/// any homeserver's runtime so lookups can't starve its other blocking work or
/// outlive its shutdown.
struct Pool {
    jobs: mpsc::Sender<Job>,
    size: usize,
}

impl Pool {
    fn new(threads: usize) -> io::Result<Self> {
        let (jobs, queue) = mpsc::channel::<Job>();
        let queue = Arc::new(Mutex::new(queue));
        for _ in 0..threads {
            let queue = Arc::clone(&queue);
            thread::Builder::new()
                .name("gai_resolver".to_owned())
                .spawn(move || loop {
                    let job = queue.lock().expect("gai_resolver queue poisoned").recv();
                    let Ok(job) = job else { return };
                    // A panic fails only its own caller.
                    let _ = panic::catch_unwind(AssertUnwindSafe(job));
                })?;
        }
        Ok(Pool {
            jobs,
            size: threads,
        })
    }

    /// Runs `f` on a pool thread once one is free, unless the caller has gone
    /// by then.
    async fn run<T: Send + 'static>(
        &self,
        f: impl FnOnce() -> T + Send + 'static,
    ) -> io::Result<T> {
        let (result, receiver) = oneshot::channel();
        self.jobs
            .send(Box::new(move || {
                if !result.is_closed() {
                    let _ = result.send(f());
                }
            }))
            .map_err(|_| io::Error::other("gai_resolver threads are gone"))?;
        receiver
            .await
            .map_err(|_| io::Error::other("lookup panicked"))
    }
}

/// `getaddrinfo` with `SOCK_STREAM`, `AF_UNSPEC` and no flags, at most
/// as many at once as the process's pool has threads.
pub struct GaiLookup {
    pool: Arc<Pool>,
}

impl GaiLookup {
    /// The first call sizes the process's pool; later calls share it.
    ///
    /// Every homeserver in the process shares the one pool, so a process
    /// hosting many homeservers may need more than the default 20 threads to
    /// keep one homeserver's slow lookups from delaying the others.
    pub fn new(threads: usize) -> io::Result<Self> {
        if threads == 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "a gai_resolver pool needs at least one thread",
            ));
        }
        let mut pool = POOL.lock().expect("gai_resolver pool poisoned");
        let pool = match &*pool {
            Some(pool) => Arc::clone(pool),
            None => Arc::clone(pool.insert(Arc::new(Pool::new(threads)?))),
        };
        if pool.size != threads {
            log::warn!(
                "gai_resolver pool already has {} threads; ignoring {threads}",
                pool.size
            );
        }
        Ok(GaiLookup { pool })
    }
}

#[async_trait]
impl AddrLookup for GaiLookup {
    async fn lookup(&self, host: &str, port: u16) -> io::Result<Vec<SocketAddr>> {
        let host = host.to_owned();
        self.pool
            .run(move || (host.as_str(), port).to_socket_addrs().map(Vec::from_iter))
            .await?
    }
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicBool, Ordering};

    use futures::{executor::block_on, FutureExt};

    use super::*;

    #[test]
    fn looks_up_a_literal() {
        let addrs = block_on(GaiLookup::new(4).unwrap().lookup("127.0.0.1", 8448));
        assert_eq!(addrs.unwrap(), [SocketAddr::from(([127, 0, 0, 1], 8448))]);
    }

    /// Every test asks for 4 threads first, so whichever runs first sizes it.
    #[test]
    fn the_first_size_wins() {
        assert_eq!(GaiLookup::new(4).unwrap().pool.size, 4);
        assert_eq!(GaiLookup::new(8).unwrap().pool.size, 4);
    }

    #[test]
    fn a_panic_fails_only_its_caller() {
        let pool = Pool::new(1).unwrap();
        let panicked = block_on(pool.run(|| panic!("in a lookup")));
        assert_eq!(panicked.unwrap_err().to_string(), "lookup panicked");
        assert_eq!(block_on(pool.run(|| 1)).unwrap(), 1);
    }

    #[test]
    fn a_queued_job_whose_caller_has_gone_is_skipped() {
        let pool = Pool::new(1).unwrap();
        let (started_tx, started) = mpsc::channel();
        let (release, released) = mpsc::channel::<()>();
        let mut blocker = Box::pin(pool.run(move || {
            started_tx.send(()).unwrap();
            released.recv().unwrap();
        }));
        assert!(blocker.as_mut().now_or_never().is_none());
        started.recv().unwrap();

        let ran = Arc::new(AtomicBool::new(false));
        let abandoned = pool.run({
            let ran = Arc::clone(&ran);
            move || ran.store(true, Ordering::SeqCst)
        });
        assert!(abandoned.now_or_never().is_none());

        release.send(()).unwrap();
        block_on(blocker).unwrap();
        assert_eq!(block_on(pool.run(|| 1)).unwrap(), 1);
        assert!(!ran.load(Ordering::SeqCst));
    }
}
