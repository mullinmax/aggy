-- The first release of the candidate picture models failed every picture on
-- installs whose image service was not told which extra models it may load
-- (it refused them all). The service now allows them by default, so the rows
-- that recorded those refusals are cleared and the pictures are tried again
-- straight away instead of after their back-off.

DELETE FROM experiment_embeddings WHERE vector IS NULL;
