create or replace function public.tomato_revision(passphrase text)
returns jsonb language plpgsql stable security definer set search_path = '' as $$
declare v bigint;
begin
 select revision into v from tomato_private.checkpoints
 where id=1 and verifier=encode(sha256(convert_to(passphrase,'UTF8')),'hex');
 if not found then raise insufficient_privilege using message='Access denied'; end if;
 return jsonb_build_object('revision',v);
end; $$;
revoke all on function public.tomato_revision(text) from public,authenticated;
grant execute on function public.tomato_revision(text) to anon;
