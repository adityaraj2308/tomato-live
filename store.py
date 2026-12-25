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
    for table in ("jobs", "offers", "attempts"):
        db.execute(f"delete from {table} where order_id=?", (oid,))


surge_radius = max(radius, float(os.getenv("SURGE_RADIUS_KM", "8")))


def pressure(d, now):
    waiting = one(
        "select count(*) from jobs j where not exists(select 1 from offers f where f.order_id=j.order_id and expires>?)",
        now,
        d=d,
    )[0]
    surge = waiting >= 5
    return dict(
        waiting=waiting, surge=surge, radius_km=surge_radius if surge else radius
    )


def dispatch(d, oid, now):
    radius = pressure(d, now)["radius_km"]
    d.execute("delete from offers where order_id=?", (oid,))
    shop = one(
        "select a.* from actors a join orders o on o.restaurant_id=a.id where o.id=?",
        oid,
        d=d,
    )
    x, y = shop["lat"], shop["lng"]
    dx = radius / 110
    dy = dx / max(0.00001, math.cos(math.radians(min(90, abs(x) + dx))))
    if abs(y) + dy >= 180:
        dy = 360
    candidates = d.execute(
        """select a.* from geo g cross join actors a on a.rowid=g.rid
 where g.maxlat>=? and g.minlat<=? and g.maxlng>=? and g.minlng<=? and a.seen>?
 and not exists(select 1 from attempts where order_id=? and rider_id=a.id)
 and (select count(*) from offers where rider_id=a.id and expires>?) +
 (select count(*) from orders where rider_id=a.id and status in ('READY','PICKED_UP')) < a.capacity""",
        (x - dx, x + dx, y - dy, y + dy, now - 60, oid, now),
    )
    best = min(((distance(shop, r), r["id"]) for r in candidates), default=None)
    due = now + 1
    if best and best[0] <= radius:
        due = now + 30
        d.execute("insert into offers values(?,?,?,?)", (uid(), oid, best[1], due))
        d.execute("insert into attempts values(?,?)", (oid, best[1]))
    else:
        d.execute("delete from attempts where order_id=?", (oid,))
    d.execute("update jobs set due=? where order_id=?", (due, oid))


def worker(stop):
    d = connect()
    while not stop.wait(0.1):
        try:
            for i in range(100):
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
                        dispatch(d, j[0], now)
                time.sleep(0.001)
        except Exception:
            logging.exception("Dispatch retry")
    d.close()
