
PYTHONPATH=src python3 -m verkada_asbuilt_v2.main all \
  --api-key "$VERKADA_API_TOKEN" \
  --camera-endpoints "/cameras/v1/devices" \
  --camera-snapshot-endpoints "/cameras/v1/footage/thumbnails/latest,/cameras/v1/footage/thumbnails,/cameras/v1/footage/thumbnails/link"

echo "To run this again with just reporting function, run; PYTHONPATH=src python3 -m verkada_asbuilt_v2.main report --run-folder output/20260304-141436 "
