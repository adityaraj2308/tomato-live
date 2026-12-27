from routing import distance
import sqlite3, os, math, time, logging
from contextlib import contextmanager
from uuid import uuid4

path = os.getenv("DB_PATH", "tomato.db")
radius = float(os.getenv("RADIUS_KM", "5"))


def connect():
    d = sqlite3.connect(path, timeout=5, check_same_thread=False, isolation_level=None)
    d.row_factory = sqlite3.Row
    d.execute("pragma synchronous=NORMAL")
    return d


db = connect()
db.executescript("""
pragma journal_mode=WAL;
create table if not exists pools(actor text primary key,pool text not null);
create table if not exists lab_customers(customer text primary key,expires real);
create table if not exists sandbox(actor text primary key);
create table if not exists audit(seq integer primary key,oid text,kind text,at real,rider text);
create index if not exists by_order on audit(oid,seq);
create table if not exists failures(oid text primary key,tries integer,reason text,dead integer);
create table if not exists latency(oid text primary key,seconds real);

create table if not exists actors(id text primary key, role text,lat real,lng real,seen real,capacity int);
create virtual table if not exists geo using rtree(rid,minlat,maxlat,minlng,maxlng);
create index if not exists recent on actors(seen);
create table if not exists orders(id text primary key,customer_id text,restaurant_id text,total real,status text,paid int,rider_id text,lat real,lng real,created real,changed real,key text,fingerprint text,unique(customer_id,key));
create trigger if not exists assignment_guard before update of rider_id on orders
when new.rider_id is not null
begin
 select case when old.rider_id is not null or old.status!='READY' or old.paid!=1
 then raise(abort,'Invalid assignment') end;
 select case when (select count(*) from orders where rider_id=new.rider_id and status in ('READY','PICKED_UP')) >=
 coalesce((select capacity from actors where id=new.rider_id and role='rider'),0)
 then raise(abort,'Capacity reached') end;
end;
create trigger if not exists created after insert on orders begin
 insert into audit(oid,kind,at) values(new.id,'PLACED',new.created);
end;
create trigger if not exists track_change after update on orders begin
 insert into audit(oid,kind,at,rider) values(new.id,
 case when old.paid<>new.paid then 'PAID' when new.status<>old.status then new.status when new.rider_id is null then 'REQUEUED' else 'ASSIGNED' end,new.changed,coalesce(new.rider_id,old.rider_id));
end;
create trigger if not exists observe after update of rider_id on orders when new.rider_id is not null begin
 insert or replace into latency values(new.id,max(0,new.changed-old.changed));
end;
create index if not exists stages on orders(status,changed);
create index if not exists loads on orders(rider_id,status);
create table if not exists payments(id text primary key,order_id text unique);
create table if not exists jobs(order_id text primary key,due real);
create index if not exists pending on jobs(due);
create table if not exists offers(offer_id text primary key,order_id text unique,rider_id text,expires real);
create index if not exists held on offers(rider_id,expires);
create table if not exists attempts(order_id text,rider_id text,primary key(order_id,rider_id));
""")


def uid():
    return uuid4().hex


@contextmanager
def transaction(d=db):
    d.execute("begin immediate")
    try:
        yield
        d.commit()
    except BaseException:
        d.rollback()
        raise


def one(sql, *args, d=db):
    return d.execute(sql, args).fetchone()


def locate(rid, lat, lng, now):
    db.execute("update actors set lat=?,lng=?,seen=? where id=?", (lat, lng, now, rid))
    db.execute(
        "insert or replace into geo select rowid,lat,lat,lng,lng from actors where id=?",
        (rid,),
    )


def load(d, rid):
    return one(
        "select count(*) from orders where rider_id=? and status in ('READY','PICKED_UP')",
        rid,
        d=d,
    )[0]


def clear(oid):
    db.execute("delete from failures where oid=?", (oid,))
    for table in ("jobs", "offers", "attempts"):
        db.execute(f"delete from {table} where order_id=?", (oid,))


surge_radius = max(radius, float(os.getenv("SURGE_RADIUS_KM", "8")))


def pool(d, actor_id):
    row = one("select pool from pools where actor=?", actor_id, d=d)
    return row[0] if row else None


def pressure(d, now, sandbox=False):
    waiting = one(
        "select count(*) from jobs j join orders o on j.order_id=o.id where (o.restaurant_id in (select actor from sandbox))=? and not exists(select 1 from pools where actor=o.restaurant_id) and not exists(select 1 from offers f where f.order_id=j.order_id and expires>?)",
        int(sandbox),
        now,
        d=d,
    )[0]
    surge = waiting >= 5
    return dict(
        waiting=waiting, surge=surge, radius_km=surge_radius if surge else radius
    )


def dispatch(d, oid, now):

    d.execute("delete from offers where order_id=?", (oid,))
    shop = one(
        "select a.* from actors a join orders o on o.restaurant_id=a.id where o.id=?",
        oid,
        d=d,
    )
    simulated = bool(one("select 1 from sandbox where actor=?", shop["id"], d=d))
    group = pool(d, shop["id"])
    # Only the threshold matters here. Avoid counting the entire backlog per job.
    surge = one(
        """select 1 from jobs j join orders o on j.order_id=o.id
        where (o.restaurant_id in (select actor from sandbox))=?
        and (select pool from pools where actor=o.restaurant_id) is ?
        and not exists(select 1 from offers f where f.order_id=j.order_id and expires>?)
        limit 1 offset 4""",
        int(simulated),
        group,
        now,
        d=d,
    )
    search_radius = surge_radius if surge else radius
    x, y = shop["lat"], shop["lng"]
    dx = search_radius / 110
    dy = dx / max(0.00001, math.cos(math.radians(min(90, abs(x) + dx))))
    if abs(y) + dy >= 180:
        dy = 360
    candidates = d.execute(
        """select a.* from geo g cross join actors a on a.rowid=g.rid
 where g.maxlat>=? and g.minlat<=? and g.maxlng>=? and g.minlng<=? and a.seen>?
 and (a.id in (select actor from sandbox))=?
 and (select pool from pools where actor=a.id) is ?
 and not exists(select 1 from attempts where order_id=? and rider_id=a.id)
 and (select count(*) from offers where rider_id=a.id and expires>?) +
 (select count(*) from orders where rider_id=a.id and status in ('READY','PICKED_UP')) < a.capacity""",
        (x - dx, x + dx, y - dy, y + dy, now - 60, int(simulated), group, oid, now),
    )
    from routing import plan, active

    best = None
    target = one("select * from orders where id=?", oid, d=d)
    for r in sorted(candidates, key=lambda r: (distance(shop, r), r["id"])):
        km = distance(shop, r)
        if km > search_radius:
            break
        existing = active(d, r["id"])
        # Pending offers also reserve capacity. Include the first one in
        # the detour check even when neither offer has been accepted.
        if not existing and r["capacity"] > 1:
            existing = d.execute(
                """select o.* from offers f join orders o on o.id=f.order_id
                where f.rider_id=? and f.expires>?""",
                (r["id"], now),
            ).fetchall()
        if len(existing) == 1:
            first = existing[0]
            paired = plan(d, r, [first, target])
            eta = {
                s["order_id"]: s["eta_seconds"]
                for s in paired["stops"]
                if s["kind"] == "dropoff"
            }
            if any(
                eta[o["id"]] > plan(d, r, [o])["stops"][-1]["eta_seconds"] + 480
                for o in (first, target)
            ):
                continue
        best = (km, r["id"])
        break
    due = now + (5 if now - target["changed"] > 120 else 1)
    if best and best[0] <= search_radius:
        due = now + 30
        d.execute("insert into offers values(?,?,?,?)", (uid(), oid, best[1], due))
        d.execute(
            "insert into audit(oid,kind,at,rider) values(?,?,?,?)",
            (oid, "OFFERED", now, best[1]),
        )
        d.execute("insert into attempts values(?,?)", (oid, best[1]))
    else:
        d.execute("delete from attempts where order_id=?", (oid,))
    d.execute("update jobs set due=? where order_id=?", (due, oid))


def retry(d, oid, now, reason):
    if not one("select 1 from jobs where order_id=?", oid, d=d):
        return
    prev = one("select tries from failures where oid=?", oid, d=d)
    tries = prev[0] + 1 if prev else 1
    d.execute(
        "insert or replace into failures values(?,?,?,?)",
        (oid, tries, reason, int(tries >= 5)),
    )
    if tries >= 5:
        d.execute("delete from jobs where order_id=?", (oid,))
        d.execute("delete from offers where order_id=?", (oid,))
    else:
        d.execute(
            "update jobs set due=? where order_id=?", (now + 2 ** (tries - 1), oid)
        )


def recover(d, now):
    stale = d.execute(
        """select o.id,o.rider_id from orders o join actors a on a.id=o.rider_id
 where o.status='READY' and a.seen<=?""",
        (now - 60,),
    ).fetchall()
    for oid, rid in stale:
        d.execute("update orders set rider_id=null,changed=? where id=?", (now, oid))
        d.execute("insert or replace into jobs values(?,?)", (oid, now))
        d.execute("insert or ignore into attempts values(?,?)", (oid, rid))
    return stale


def worker(stop, wake=None):
    d = connect()
    next_scan = 0
    while not stop.wait(0.1):
        try:
            if time.time() >= next_scan:
                with transaction(d):
                    stale = recover(d, time.time())
                if wake:
                    for oid, rid in stale:
                        wake(oid, rid)
                next_scan = time.time() + 2
            for _ in range(100):
                if not one("select 1 from jobs where due<=?", time.time(), d=d):
                    break
                with transaction(d):
                    now = time.time()
                    j = one(
                        "select order_id from jobs where due<=? order by due limit 1",
                        now,
                        d=d,
                    )
                    if j:
                        d.execute("savepoint offer_job")
                        try:
                            dispatch(d, j[0], now)
                            d.execute("delete from failures where oid=?", (j[0],))
                        except Exception as exc:
                            d.execute("rollback to offer_job")
                            retry(d, j[0], now, type(exc).__name__)
                            logging.exception("Dispatch job failed")
                        finally:
                            d.execute("release offer_job")
                time.sleep(0.001)
        except Exception:
            logging.exception("Dispatch worker retry")
    d.close()
