-- Read-only operational inspection. Does not change queue or main registry.
select count(*) total,count(*) filter (where coordinate_quality='missing') missing,
 count(*) filter (where latitude is not null and longitude is not null) coordinates,
 count(*) filter (where is_public) public
from public.data_russian_heritage_places;
select count(*) total,count(*) filter (where review_status='pending') pending,
 count(*) filter (where review_status='reviewed') reviewed,
 count(*) filter (where review_status='pending' and 'done' in (rgz_status,nominatim_status,geoapify_status,locationiq_status,radar_status)) pending_with_candidates,
 count(*) filter (where processing_owner is not null and processed_time>now()-interval '1 hour') active
from public.data_russian_heritage_geocode_queue;
select v.provider,v.status,count(*) from public.data_russian_heritage_geocode_queue q
 cross join lateral (values ('rgz',rgz_status),('geoapify',geoapify_status),('locationiq',locationiq_status),('nominatim',nominatim_status),('radar',radar_status)) v(provider,status)
 where q.review_status='pending' group by 1,2 order by 1,2;
select * from public.data_russian_heritage_geocode_usage order by day desc,provider;
