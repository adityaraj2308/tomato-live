-- Apply after checkpoint.sql. No public table grants.
create table tomato_private.orders (
 id text primary key, customer_id text not null, restaurant_id text not null,
 total numeric not null check(total>0), state text not null,
 paid boolean not null, rider_id text, modified double precision not null,
 idempotency_key text not null, unique(customer_id,idempotency_key),
 check(state in ('PLACED','ACCEPTED','READY','PICKED_UP','DELIVERED','CANCELLED')),
 check(state in ('PLACED','CANCELLED') or paid),
 check(state not in ('PICKED_UP','DELIVERED') or rider_id is not null)
);
create table tomato_private.payments (
 event_id text primary key, order_id text unique references tomato_private.orders(id)
);
create index assignments on tomato_private.orders(rider_id,state);
alter table tomato_private.orders enable row level security;
alter table tomato_private.payments enable row level security;
create or replace function public.tomato_commit(passphrase text,expected bigint,body text,changes jsonb,receipts jsonb)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare result jsonb;
begin
 if body is null or expected is null then raise exception 'Missing revision'; end if;
 -- Authenticate and lock the checkpoint. Every change rolls back on conflict.
 if left(body,1)='+' then
   result := public.tomato_checkpoint(passphrase);
   body := (result->>'payload') || chr(10) || substr(body,2);
 end if;
 result := public.tomato_checkpoint(passphrase,expected,body);
 insert into tomato_private.orders(id,customer_id,restaurant_id,total,state,paid,rider_id,modified,idempotency_key)
 select x->>0,x->>1,x->>2,(x->>3)::numeric,x->>4,(x->>5)::int=1,x->>6,(x->>10)::double precision,x->>11
 from jsonb_array_elements(changes) as x
 on conflict(id) do update set state=excluded.state,paid=excluded.paid,rider_id=excluded.rider_id,modified=excluded.modified;
 insert into tomato_private.payments(event_id,order_id)
 select x->>0,x->>1 from jsonb_array_elements(receipts) as x
 on conflict(event_id) do nothing;
 if exists(select 1 from jsonb_array_elements(receipts) x join tomato_private.payments p on p.event_id=x->>0 where p.order_id<>x->>1)
 then raise exception 'Mismatched payment'; end if;
 return result;
end; $$;
revoke all on function public.tomato_commit(text,bigint,text,jsonb,jsonb) from public,authenticated;
grant execute on function public.tomato_commit(text,bigint,text,jsonb,jsonb) to anon;
