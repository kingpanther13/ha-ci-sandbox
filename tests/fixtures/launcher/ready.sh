kill -0 "$APP_PID" && echo "start $(cat /data/hub/starts.txt)" > /data/hub/ready-ran
