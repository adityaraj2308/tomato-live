create schema if not exists tomato_private;
revoke all on schema tomato_private from public, anon, authenticated;
create table tomato_private.checkpoints (
 id int primary key check(id=1), revision bigint not null default 0,
 verifier text not null, payload text, updated_at timestamptz default now()
);
alter table tomato_private.checkpoints enable row level security;
insert into tomato_private.checkpoints(id,verifier) values (1,'REPLACE_WITH_SHA256');
create or replace function public.tomato_checkpoint(passphrase text, expected bigint default null, body text default null)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare v bigint; p text;
begin
 select revision,payload into v,p from tomato_private.checkpoints
 where id=1 and verifier=encode(sha256(convert_to(passphrase,'UTF8')),'hex') for update;
 if not found then raise insufficient_privilege using message='Access denied'; end if;
 if expected is null and body is null then return jsonb_build_object('revision',v,'payload',p); end if;
 if expected is distinct from v or body is null or length(body)>12000000 then raise exception 'Checkpoint rejected'; end if;
 update tomato_private.checkpoints set revision=v+1,payload=body,updated_at=now() where id=1;
 return jsonb_build_object('revision',v+1);
end; $$;
revoke all on function public.tomato_checkpoint(text,bigint,text) from public,authenticated;
grant execute on function public.tomato_checkpoint(text,bigint,text) to anon;
