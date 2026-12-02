using System.Collections;
using System.Text;
using UnityEngine;
using UnityEngine.Networking;

// Minimal example: send the player's map-local coordinates to the overlay app.
// Put this component on a persistent GameObject and assign playerTransform.
public class UnityGameBridge : MonoBehaviour
{
    [Header("References")]
    public Transform playerTransform;

    [Header("Map bounds in Unity world units")]
    public Vector2 mapBottomLeftXZ = Vector2.zero; // world X/Z at the map's lower-left corner
    public float mapWidthMeters = 8000f;
    public float mapHeightMeters = 8000f;
    public string mapName = "MyMap";

    [Header("Send rate")]
    [Range(1, 20)] public int updatesPerSecond = 10;

    [System.Serializable]
    public class PointDto
    {
        public float x;
        public float y;
    }

    [System.Serializable]
    public class StateDto
    {
        public string map_name;
        public float map_width_m;
        public float map_height_m;
        public PointDto player;
    }

    private void Start()
    {
        StartCoroutine(SendLoop());
    }

    private IEnumerator SendLoop()
    {
        var wait = new WaitForSeconds(1f / Mathf.Max(1, updatesPerSecond));
        while (true)
        {
            if (playerTransform != null)
            {
                Vector3 p = playerTransform.position;
                var state = new StateDto
                {
                    map_name = mapName,
                    map_width_m = mapWidthMeters,
                    map_height_m = mapHeightMeters,
                    player = new PointDto
                    {
                        x = p.x - mapBottomLeftXZ.x,
                        y = p.z - mapBottomLeftXZ.y // Unity Z maps to map-up / north
                    }
                };

                string json = JsonUtility.ToJson(state);
                using (var request = new UnityWebRequest("http://127.0.0.1:8765/state", "POST"))
                {
                    byte[] body = Encoding.UTF8.GetBytes(json);
                    request.uploadHandler = new UploadHandlerRaw(body);
                    request.downloadHandler = new DownloadHandlerBuffer();
                    request.SetRequestHeader("Content-Type", "application/json");
                    yield return request.SendWebRequest();
                    // Optional: inspect request.result / request.error when debugging.
                }
            }
            yield return wait;
        }
    }
}
